"""For a backup, only "not there" means missing (#3961, #3962, #3963, #3985, #3986).

Anything that is there and cannot be read stops the backup, with no new archive left and no
earlier one pruned. Each case here is one a backup once answered with an archive that held less,
said nothing, and verified.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import errno
import io
import os
import shutil
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, config, doctor, routes  # noqa: E402
from diaktoros.cli import common as cli_common  # noqa: E402
from diaktoros.state import backup, backup_reads, backup_walk  # noqa: E402

EIO = OSError(errno.EIO, "Input/output error")


def failing(method: str, at: Path, error: OSError = EIO):
    """``Path.<method>`` raises ``error`` for path ``at`` and is itself for every other. For
    ``stat``, only when it follows a symlink: ``lstat`` is ``stat`` asked not to."""
    real = getattr(Path, method)

    def answer(path, *args, **kwargs):
        if path == at and kwargs.get("follow_symlinks", True):
            raise error
        return real(path, *args, **kwargs)
    return mock.patch.object(Path, method, autospec=True, side_effect=answer)


class Fixture(tb.Base):
    def refused(self, saying: str, broken):
        """Two default backups, then one made while ``broken`` (a patch) is in force, which must
        fail: nothing new is left, nothing pruned."""
        kept = [backup.create(keep=0) for _ in range(2)]
        before = sorted(kept[0].parent.iterdir())
        with broken, self.assertRaises(backup.BackupError) as raised:
            backup.create(keep=1)
        self.assertIn(saying, str(raised.exception))
        self.assertEqual(sorted(kept[0].parent.iterdir()), before, "no new archive, none pruned")

    def archived(self, out: Path) -> set[str]:
        return {entry["path"] for entry in backup.read_manifest(out)["files"]}


class LinkedStateDirectory(Fixture):
    """#3961: a state directory moved to another disk and linked back."""

    def setUp(self):
        super().setUp()
        self.elsewhere = self.root / "big-disk" / "one"
        self.elsewhere.parent.mkdir()
        self.state.rename(self.elsewhere)
        self.state.symlink_to(self.elsewhere, target_is_directory=True)
        self.queue = self.state / "queue.json"
        self.out = self.root / "b.tar.gz"

    def test_what_the_link_points_to_is_backed_up_under_its_usual_path(self):
        backup.create(self.out)
        self.assertIn(str(self.queue), self.archived(self.out), "by the loop's own spelling")
        self.assertFalse([path for path in self.archived(self.out) if "big-disk" in path])
        self.assertEqual(backup.verify(self.out)[1], [])

    def test_on_a_host_without_the_link_a_restore_makes_an_ordinary_directory(self):
        text = self.queue.read_text()
        backup.create(self.out)
        self.state.unlink()                         # a new machine: no link, no other disk
        code, out = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=False, force=True)
        self.assertEqual(code, 0, out)
        self.assertTrue(self.state.is_dir() and not self.state.is_symlink())
        self.assertEqual(self.queue.read_text(), text)

    def test_with_the_link_still_there_a_restore_says_why_and_what_to_do(self):
        (self.elsewhere / "second.json").write_text("{}")
        backup.create(self.out)
        before = self.queue.read_text()
        self.queue.write_text('{"changed": "since"}')
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                code, out = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=dry_run,
                                         force=True)
                self.assertEqual(code, 2, out)
                self.assertEqual(out.count(f"{self.state} is a symlink (to {self.elsewhere})"), 1,
                                 "said once, not once for each file behind the link")
                self.assertIn("a restore never writes to a path behind a symlink", out)
                self.assertIn(f"mv {self.state} {self.state}.link", out)
                self.assertIn("restore again", out)
                self.assertEqual(self.queue.read_text(), '{"changed": "since"}', "nothing written")
        self.assertNotEqual(before, self.queue.read_text())

    def test_a_link_to_nothing_is_a_state_directory_that_is_not_there(self):
        self.state.unlink()
        self.state.symlink_to(self.root / "gone")
        backup.create(self.out)
        self.assertNotIn(str(self.queue), self.archived(self.out))

    def test_a_link_that_cannot_be_followed_stops_the_backup(self):
        self.refused(f"cannot read {self.state}: Input/output error", failing("stat", self.state))


class NestedRoots(unittest.TestCase):
    """#3962: one walked directory inside another."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, True)
        self.outer = self.root / "state"
        self.inner = self.outer / "b" / "c"
        self.inner.mkdir(parents=True)
        (self.inner / "f").write_text("mine")
        self.outside = self.root / "outside"
        (self.outside / "c").mkdir(parents=True)
        (self.outside / "c" / "f").write_text("SECRET")
        self.tar = tarfile.open(fileobj=io.BytesIO(), mode="w")
        self.addCleanup(self.tar.close)

    def walk(self, *roots):
        for root in roots:
            backup_walk.entries(root, backup.BackupError)

    def test_a_symlink_put_between_two_walked_roots_is_not_followed(self):
        for walked in ((self.outer,), (self.outer, self.inner)):
            with self.subTest(inner_root_walked=len(walked) == 2):
                self.walk(*walked)
                (self.outer / "b").rename(self.root / "moved")
                (self.outer / "b").symlink_to(self.outside, target_is_directory=True)
                with self.assertRaises(OSError):
                    backup_walk.add(self.tar, self.inner / "f", "files/0")
                self.assertEqual(self.tar.getnames(), [])
                (self.outer / "b").unlink()
                (self.root / "moved").rename(self.outer / "b")

    def test_a_walked_root_replaced_by_another_directory_is_not_read(self):
        self.walk(self.inner)
        self.inner.rename(self.root / "moved")
        (self.outside / "c").rename(self.inner)
        with self.assertRaises(OSError) as raised:
            backup_walk.add(self.tar, self.inner / "f", "files/0")
        self.assertEqual(raised.exception.errno, errno.ESTALE)

    def test_a_symlink_that_was_there_when_the_roots_were_walked_still_works(self):
        """A state directory reached through a link inside another one: backed up today."""
        (self.outer / "link").symlink_to(self.outside, target_is_directory=True)
        through = self.outer / "link" / "c"
        self.walk(self.outer, through)
        backup_walk.add(self.tar, through / "f", "files/0")
        backup_walk.add(self.tar, self.inner / "f", "files/1")
        self.assertEqual(self.tar.getnames(), ["files/0", "files/1"])


class LockFile(Fixture):
    """#3963: a lock-named file directly in a state directory."""

    def test_one_that_cannot_be_examined_stops_the_backup(self):
        lock = self.state / "state.lock"
        lock.write_text("data")
        self.refused(f"cannot read {lock}: Input/output error", failing("stat", lock))

    def test_an_empty_one_is_left_out_and_one_with_data_is_kept(self):
        empty, full = self.state / "state.lock", self.state / "sweep.lock"
        empty.touch()
        full.write_text("data")
        self.assertIn(full.name, backup._LOCK_NAMES)
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.assertIn(str(full), self.archived(out))
        self.assertNotIn(str(empty), self.archived(out))

    def test_one_gone_since_the_listing_is_nothing_to_archive(self):
        lock = self.state / "state.lock"
        self.assertTrue(backup._transient(lock, self.state))


class RoutesAndJob(Fixture):
    """#3985: the route registry and the scheduler's job store."""

    def test_a_registry_that_cannot_be_read_stops_the_backup(self):
        registry = routes.subs_path()
        denied = PermissionError(errno.EACCES, "Permission denied")
        for name, broken in (("examined", failing("stat", registry)),
                             ("read", failing("read_text", registry, denied))):
            with self.subTest(cannot_be=name):
                self.refused(f"cannot read the route registry {registry}"
                             if name == "read" else f"cannot read {registry}", broken)

    def test_a_registry_that_is_not_a_table_of_routes_stops_the_backup(self):
        registry, good = routes.subs_path(), routes.subs_path().read_text()
        for text, saying in ((good[: len(good) // 2], "it is not JSON"),
                             ("[]", "it holds no table of routes"),
                             ("\xff\xfe".encode("latin-1"), "cannot read the route registry")):
            with self.subTest(saying=saying):
                kept = [backup.create(keep=0) for _ in range(2)]
                registry.write_bytes(text if isinstance(text, bytes) else text.encode())
                with self.assertRaises(backup.BackupError) as raised:
                    backup.create(keep=1)
                self.assertIn(saying, str(raised.exception))
                self.assertTrue(all(path.exists() for path in kept))
                registry.write_text(good)
                self.assertEqual(routes.all_routes() and "one-review" in routes.all_routes(), True)

    @unittest.skipIf(os.geteuid() == 0, "root reads a file whatever its mode")
    def test_a_registry_without_permission_stops_the_backup(self):
        registry = routes.subs_path()
        kept = [backup.create(keep=0) for _ in range(2)]
        registry.chmod(0)
        self.addCleanup(registry.chmod, 0o600)
        with self.assertRaises(backup.BackupError) as raised:
            backup.create(keep=1)
        self.assertIn(f"cannot read the route registry {registry}", str(raised.exception))
        self.assertTrue(all(path.exists() for path in kept))

    def test_no_registry_is_no_routes(self):
        routes.subs_path().unlink()
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.assertEqual(backup.read_manifest(out)["routes"], {})

    def test_the_everyday_reader_stays_best_effort(self):
        routes.subs_path().write_text("{ not json")
        self.assertEqual(routes.all_routes(), {})

    def test_a_job_store_that_cannot_be_read_stops_the_backup(self):
        store = doctor.cron_store()
        unreadable = mock.patch.object(cli_common, "_cron_jobs",
                                       return_value=(None, f"{store} is not readable JSON (x)"))
        self.refused(f"cannot read the scheduler's job store: {store} is not readable JSON",
                     unreadable)
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text("{}")
        self.refused(f"cannot read {store}: Input/output error", failing("stat", store))

    def test_no_job_is_no_job(self):
        self.jobs = []
        out = self.root / "b.tar.gz"
        backup.create(out)
        self.assertIsNone(backup.read_manifest(out)["cron"])

    def test_what_a_restore_would_overwrite_is_read_the_same_way(self):
        out = self.root / "b.tar.gz"
        backup.create(out)
        manifest = backup.read_manifest(out)
        self.assertIn("route one-review", backup.existing(manifest))
        with failing("stat", routes.subs_path()), self.assertRaises(backup.BackupError):
            backup.existing(manifest)
        with failing("lstat", self.state / "queue.json"), self.assertRaises(backup.BackupError):
            backup.existing(manifest)


class OneListing(Fixture):
    """#3986: the loop files are listed once, and the loops come from that list."""

    def listings(self):
        """A patch of ``os.scandir`` that counts the listings of the loop files' directory."""
        cfg, real, seen = config.config_dir(), os.scandir, []

        def scandir(path="."):
            if not isinstance(path, int) and Path(os.fspath(path)) == cfg:
                seen.append(path)
                if self.fail_first and len(seen) == 1:
                    raise OSError(errno.EIO, "Input/output error")
            return real(path)
        return mock.patch.object(os, "scandir", side_effect=scandir), seen

    def test_a_backup_lists_the_loop_files_once(self):
        self.fail_first = False
        patch, seen = self.listings()
        out = self.root / "b.tar.gz"
        with patch, mock.patch.object(config, "all_loops", side_effect=AssertionError("a second listing")):
            backup.create(out)
        self.assertEqual(len(seen), 1)
        manifest = backup.read_manifest(out)
        self.assertEqual(manifest["loops"], ["one"])
        self.assertIn(str(self.state / "queue.json"), self.archived(out))

    def test_one_failed_listing_stops_the_backup(self):
        """On Python 3.14 the loops' own listing answered "none" while the backup's listed the
        files: an archive with the loop files and no loop's state."""
        self.fail_first = True
        patch, seen = self.listings()
        self.refused(f"cannot read {config.config_dir()}: Input/output error", patch)
        self.assertEqual(len(seen), 1, "nothing listed again after the failure")

    def test_the_loops_are_loaded_as_all_loops_loads_them(self):
        listed = backup_reads.loop_files(backup.BackupError)
        self.assertEqual([loop["id"] for loop in backup_reads.loops(listed)],
                         [loop["id"] for loop in config.all_loops()])
        (config.config_dir() / "broken.json").write_text("{ not json")
        with self.assertRaises(config.ConfigError):
            backup_reads.loops(backup_reads.loop_files(backup.BackupError))

    def test_a_marker_that_cannot_be_examined_stops_the_backup(self):
        from diaktoros.config import install_marker
        marker = install_marker.path("one")
        self.refused(f"cannot read {marker}: Input/output error", failing("lstat", marker))


if __name__ == "__main__":
    unittest.main()
