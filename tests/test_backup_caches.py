"""A backup leaves out the caches the host builds again, and a restore does not write them (#3612).

``deps/``, ``isolated-runs/`` and ``ci-cache/`` directly in a loop's state directory: large, and
nothing reads them back. By place, not by name alone: the same name anywhere else is state.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import os
import shutil
import stat
import sys
import tarfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import ci_cache, cli, config, desktop_events, gate, hostdirs, trace  # noqa: E402
from diaktoros.state import backup, restore_checks  # noqa: E402

CACHED = ("deps/registry/a.crate", "deps/b.lock", "isolated-runs/41/work/main.rs", "ci-cache/3f9a")


class Fixture(tb.Base):
    def setUp(self):
        super().setUp()
        self.caches = [self.state / name for name in CACHED]
        self.put({path: f"cache {path.name}" for path in self.caches})
        # State that is not a cache: beside them, the same names deeper, and the same names in
        # another of the plugin's directories.
        self.deeper = self.state / "artifacts" / "7" / "deps" / "kept.txt"
        self.elsewhere = config.host_path("gate_failures") / "ci-cache" / "kept.json"
        self.log = self.state / "artifacts" / "7" / "turn.log"
        self.put({self.deeper: "deeper", self.elsewhere: "{}", self.log: "a log"})
        self.out = self.root / "b.tar.gz"

    def put(self, files: dict):
        for path, text in files.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)

    def archived(self, out: Path) -> set[str]:
        return {entry["path"] for entry in backup.read_manifest(out)["files"]}

    def old_archive(self) -> Path:
        """An archive as one made before this change: the caches are in it."""
        out = self.root / "old.tar.gz"
        with mock.patch.object(hostdirs, "CACHE_DIRS", frozenset()):
            backup.create(out)
        self.assertLessEqual({str(path) for path in self.caches}, self.archived(out))
        return out

    def restore(self, archive: Path, dry_run: bool = False):
        return self.run_cmd(cli.cmd_restore, file=str(archive), dry_run=dry_run, force=True)


class Backup(Fixture):
    def test_the_caches_are_left_out_and_everything_else_is_there(self):
        backup.create(self.out)
        archived = self.archived(self.out)
        for path in self.caches:
            self.assertNotIn(str(path), archived)
        for path in (self.state / "queue.json", self.log, self.deeper, self.elsewhere, self.db):
            self.assertIn(str(path), archived)
        self.assertEqual(backup.read_manifest(self.out)["skipped"], [], "not temps: not listed")
        self.assertEqual(backup.verify(self.out)[1], [])

    def test_the_archive_does_not_grow_with_the_caches(self):
        backup.create(self.out)
        small = self.out.stat().st_size
        self.put({self.state / "deps" / f"blob{n}": os.urandom(4096).hex() * 64 for n in range(8)})
        big = self.root / "big.tar.gz"
        backup.create(big)
        self.assertLess(abs(big.stat().st_size - small), 2048, "4 MiB of cache added nothing")

    def test_a_file_of_such_a_name_is_state(self):
        shutil.rmtree(self.state / "ci-cache")
        (self.state / "ci-cache").write_text("a file, not the cache directory")
        backup.create(self.out)
        self.assertIn(str(self.state / "ci-cache"), self.archived(self.out))

    def test_one_list_serves_the_watcher_and_trace_too(self):
        self.assertEqual(hostdirs.CACHE_DIRS, {"deps", "isolated-runs", "ci-cache"})
        self.assertIs(desktop_events.PRUNED_DIRS, hostdirs.CACHE_DIRS)
        self.assertEqual(set(trace._SKIP_NAMES(str(self.state), ["deps", "isolated-runs", "ci-cache",
                                                                 "queue.json", "runs.sqlite"])),
                         {"deps", "isolated-runs", "ci-cache", "runs.sqlite"})


class Restore(Fixture):
    def test_from_an_archive_without_them_the_caches_here_are_left_as_they_are(self):
        backup.create(self.out)
        (self.state / "queue.json").write_text('{"changed": 1}')
        self.put({path: "newer cache" for path in self.caches})
        code, out = self.restore(self.out)
        self.assertEqual(code, 0, out)
        self.assertNotIn("left out", out)
        self.assertEqual({path.read_text() for path in self.caches}, {"newer cache"})
        self.assertNotEqual((self.state / "queue.json").read_text(), '{"changed": 1}')

    def test_an_older_archives_caches_are_left_out_and_counted_the_same_both_times(self):
        old = self.old_archive()
        members = backup.verify(old)
        self.assertEqual(members[1], [], "verify reads an older archive whole")
        with tarfile.open(old, "r:gz") as tar:
            self.assertEqual(members[0], len(tar.getnames()) - 1, "every member but the manifest")
        self.put({path: "the cache on this host" for path in self.caches})
        self.put({self.deeper: "changed", self.elsewhere: "changed", self.log: "changed"})
        line = (f"restore: left out {len(self.caches)} cache file(s) the archive holds (under "
                "ci-cache/, deps/, isolated-runs/ of a loop's state directory): the host builds "
                "them again, and the caches here are left as they are")
        for dry_run in (True, False):
            code, out = self.restore(old, dry_run)
            self.assertEqual(code, 0, out)
            self.assertEqual(out.count(line), 1, out)
            for path in self.caches:
                self.assertNotIn(f"will overwrite {path}", out)
        self.assertEqual({path.read_text() for path in self.caches}, {"the cache on this host"})
        self.assertEqual((self.deeper.read_text(), self.elsewhere.read_text(), self.log.read_text()),
                         ("deeper", "{}", "a log"), "the same names elsewhere are state: restored")

    def test_onto_a_host_with_none_of_the_directories_the_next_turn_makes_them_private(self):
        old = self.old_archive()
        shutil.rmtree(self.state)                           # a new machine
        code, out = self.restore(old)
        self.assertEqual(code, 0, out)
        self.assertTrue((self.state / "queue.json").is_file())
        for name in hostdirs.CACHE_DIRS:
            self.assertFalse((self.state / name).exists(), f"{name}: not made by the restore")
        loop = config.load_id("one")
        with mock.patch("diaktoros.run_supervisor.Supervisor"):
            gate.isolated_supervisor(loop)                  # what every enqueue builds first
        ci_cache.save(loop, "check", 1, value={"state": "ok"})
        for name in hostdirs.CACHE_DIRS:
            made = (self.state / name).stat()
            self.assertTrue(stat.S_ISDIR(made.st_mode), name)
            self.assertEqual(stat.S_IMODE(made.st_mode), 0o700, name)

    def test_the_undo_backups_look_for_stray_state_does_not_walk_the_caches(self):
        """A restore never writes a cache file, so none can be state its undo backup lacks."""
        from diaktoros.state import backup_walk
        stray = self.state / "state.lock"
        stray.touch()
        with mock.patch.object(backup_walk, "entries", wraps=backup_walk.entries) as walked:
            found = restore_checks.unlisted_state([str(stray)], [], config.all_loops())
        self.assertEqual(found, [stray])
        asked = {Path(call.args[0]): call.args[2] for call in walked.call_args_list}
        self.assertEqual(asked[self.state], hostdirs.CACHE_DIRS)

    def test_what_counts_as_a_cache_is_decided_by_place(self):
        state = "/s/one"
        manifest = {"state_dirs": [state, "/s/one/deps/two", "/t"]}
        cases = {"/s/one/deps/a": True, "/s/one/isolated-runs/1/f": True, "/s/one/ci-cache/k": True,
                 "/s/one/deps": False,                      # a file of that name
                 "/s/one/artifacts/deps/a": False,          # deeper
                 "/elsewhere/deps/a": False,                # no state directory of the archive's
                 "/s/one/deps/two/queue.json": False,       # another loop's state directory
                 "/s/one/deps/two/deps/a": True,            # and that loop's own cache
                 "/t/queue.json": False}
        for path, cache in cases.items():
            with self.subTest(path=path):
                self.assertEqual(restore_checks._cache(path, manifest), cache)
        self.assertFalse(restore_checks._cache("/s/one/deps/a", {}), "no state_dirs: nothing is")


if __name__ == "__main__":
    unittest.main()
