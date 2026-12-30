"""#3535: the undo backup of a restore holds every file the restore overwrites, or nothing is written.

The undo backup lists the state of the loops configured now, and the archive decides what is
written. A loop removed by ``uninstall`` keeps its state directory, so a restore that brought the
loop back replaced its state with no copy in the undo archive it printed.
Uses the ``test_backup`` fixture: a real temporary home, ledger, state files and route registry.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import contextlib
import errno
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, config  # noqa: E402
from diaktoros.state import backup, migrate, restore_undo  # noqa: E402

SAVED, LIVE = '{"owner/one#7": {"head": "abc"}}', '{"newer": true}'


class Fixture(tb.Base):
    def setUp(self):
        super().setUp()
        self.home = self.root / "home"
        self.config = config.config_dir() / "one.json"
        self.queue = self.state / "queue.json"
        self.archive = self.root / "b.tar.gz"

    def restore(self, archive=None, dry_run=False, **kw) -> tuple[int, str]:
        return self.run_cmd(cli.cmd_restore, file=str(archive or self.archive), dry_run=dry_run,
                            force=True, **kw)

    def undo_archives(self) -> list[Path]:
        return sorted(backup.backups_dir().glob("diaktoros-pre-restore-*"))

    def install(self) -> dict[str, bytes]:
        """Every file of the live install but the lock files, by path."""
        return {str(p): p.read_bytes() for top in (self.home, config.config_dir())
                for p in sorted(top.rglob("*")) if p.is_file() and p.suffix != ".lock"}

    def assert_undoable(self, queue: Path) -> None:
        """The restore goes ahead, as its dry run says (#3835), and restoring the undo archive brings
        the replaced file back."""
        code, text = self.restore(dry_run=True)
        self.assertEqual((code, self.undo_archives()), (0, []), text)
        code, text = self.restore()
        self.assertEqual(code, 0, text)
        self.assertEqual(queue.read_text(), SAVED)
        [undo] = self.undo_archives()
        self.assertIn(str(queue), {f["path"] for f in backup.read_manifest(undo)["files"]})
        code, text = self.restore(undo)
        self.assertEqual(code, 0, text)
        self.assertEqual(queue.read_text(), LIVE)

    def assert_refused_untouched(self, named: Path, **kw) -> None:
        before = self.install()
        for dry_run in (True, False):              # the preview refuses what the restore does (#3835)
            code, text = self.restore(dry_run=dry_run, **kw)
            self.assertEqual(code, 2, text)
            self.assertIn("it would not hold 1 file(s) the restore overwrites", text)
            self.assertIn(f"move them aside: {named}{'' if dry_run else ')'}", text)
            self.assertIn("nothing was written", text)
        self.assertEqual(self.install(), before)
        self.assertEqual(self.undo_archives(), [])
        self.assertIsNone(migrate.migrating())


class UndoCovers(Fixture):
    def test_the_kept_state_of_a_removed_loop_is_in_the_undo_archive(self):
        backup.create(self.archive)
        self.queue.write_text(LIVE)
        self.config.unlink()                     # what ``uninstall`` does; it keeps the state
        self.assert_undoable(self.queue)

    def test_the_old_state_of_a_loop_that_moved_its_state_dir_is_in_the_undo_archive(self):
        backup.create(self.archive)
        self.queue.write_text(LIVE)
        moved = self.home / "state" / "diaktoros" / "one-moved"
        moved.mkdir()
        self.config.write_text(json.dumps({**json.loads(self.config.read_text()),
                                           "state_dir": str(moved)}))
        self.assert_undoable(self.queue)

    def test_a_target_spelled_another_way_is_the_same_file(self):
        good = self.root / "good.tar.gz"
        backup.create(good)

        def respell(manifest):
            for entry in manifest["files"]:
                if entry["path"] == str(self.queue):
                    entry["path"] = f"{self.state}/.//queue.json"
        tb.rewrite_manifest(good, self.archive, respell)
        self.queue.write_text(LIVE)
        self.config.unlink()
        self.assert_undoable(self.queue)

    def test_only_what_the_restore_overwrites_is_added(self):
        """Another removed loop's state, and this one's files the archive does not hold, are not
        the undo's to carry; the live loops' state is backed up whole as before."""
        backup.create(self.archive)
        self.config.unlink()
        other = self.home / "state" / "diaktoros" / "two" / "queue.json"
        other.parent.mkdir()
        other.write_text("{}")
        (self.state / "later.json").write_text("{}")
        self.assertEqual(self.restore()[0], 0)
        held = {f["path"] for f in backup.read_manifest(self.undo_archives()[0])["files"]}
        self.assertIn(str(self.queue), held)
        self.assertFalse(held & {str(other), str(self.state / "later.json")})

    def test_a_dry_run_makes_no_file_not_even_the_install_lock(self):
        """#3861: the look at what the undo backup would hold took the host's install lock."""
        backup.create(self.archive)
        (config.config_dir() / "install.lock").unlink()
        before = {path: path.stat().st_mtime_ns for path in self.root.rglob("*")}
        code, text = self.restore(dry_run=True)
        self.assertEqual((code, text.splitlines()[-1]), (0, "dry run: nothing was written"), text)
        self.assertEqual({path: path.stat().st_mtime_ns for path in self.root.rglob("*")}, before)

    def test_state_in_a_custom_directory_no_loop_uses_now_refuses_the_restore(self):
        for custom, allow in ((self.home / "custom", []), (self.root / "away", ["away"])):
            with self.subTest(custom.name):
                custom.mkdir()
                raw = json.loads(self.config.read_text())
                self.config.write_text(json.dumps({**raw, "state_dir": str(custom)}))
                (custom / "queue.json").write_text(SAVED)
                self.archive.unlink(missing_ok=True)
                backup.create(self.archive)
                (custom / "queue.json").write_text(LIVE)
                self.config.unlink()
                allowed = {"allow_state_dir": [str(self.root / name) for name in allow]}
                self.assert_refused_untouched(custom / "queue.json", **allowed)
                (custom / "queue.json").rename(custom / "aside.json")       # what it asks for
                code, text = self.restore(**allowed)
                self.assertEqual(code, 0, text)
                self.assertEqual((custom / "queue.json").read_text(), SAVED)
                self.undo_archives()[0].unlink()

    def test_an_archive_that_names_a_file_no_loop_owns_refuses_the_restore(self):
        """It is neither replaced nor copied into the undo archive: not one in the Hermes home, nor
        one directly in the state root, beside the loops' directories (review of #3802, F2)."""
        good = self.root / "good.tar.gz"
        backup.create(good)
        for owned in (True, False):              # with the loop configured, and removed
            for foreign in (self.home / ".env", self.home / "state" / "diaktoros" / "foreign.env"):
                with self.subTest(foreign.name, loop_configured=owned):
                    foreign.write_text("SECRET=live")
                    self.archive.unlink(missing_ok=True)
                    tb.rewrite_manifest(good, self.archive, lambda m, foreign=foreign: m["files"].append(
                        {"member": "files/env", "path": str(foreign), "kind": "file"}),
                        {"files/env": b"SECRET=x"})
                    self.assert_refused_untouched(foreign)
                    foreign.unlink()
            self.config.unlink(missing_ok=True)

    def with_a_lock(self, lock: Path) -> None:
        """An archive that puts data at ``lock``, where the live install has an empty file."""
        good = self.root / "good.tar.gz"
        good.unlink(missing_ok=True)
        backup.create(good)
        tb.rewrite_manifest(good, self.archive, lambda m: m["files"].append(
            {"member": "files/lock", "path": str(lock), "kind": "file"}), {"files/lock": b"NEW"})
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("")

    def test_the_plugins_own_empty_lock_is_in_the_undo_archive_when_it_is_overwritten(self):
        """A backup leaves these out; the undo of a restore that replaces one holds it."""
        custom, state = self.home / "custom", self.home / "state"
        custom.mkdir()
        raw = json.loads(self.config.read_text())
        for place, live in ((self.state, self.state),              # a loop configured now
                            (custom, custom),                      # with a directory of its own
                            (state / "diaktoros" / "removed", self.state),
                            (state / "diaktoros-gate-failures", self.state)):
            with self.subTest(place.name):
                self.config.write_text(json.dumps({**raw, "state_dir": str(live)}))
                lock = place / "state.lock"
                spare = lock.with_name("breach.lock")
                self.with_a_lock(lock)
                spare.write_text("")
                code, text = self.restore()
                self.assertEqual((code, lock.read_text()), (0, "NEW"), text)
                [undo] = self.undo_archives()
                held = {f["path"] for f in backup.read_manifest(undo)["files"]}
                self.assertIn(str(lock), held)
                self.assertNotIn(str(spare), held)             # not overwritten: left out as ever
                code, text = self.restore(undo)
                self.assertEqual((code, lock.read_text()), (0, ""), text)
                for path in self.undo_archives():
                    path.unlink()

    def test_an_empty_file_with_a_locks_name_elsewhere_refuses_the_restore(self):
        """Review of #3802, F1: the name alone does not make it this plugin's."""
        lock = self.home / "other" / "state.lock"
        self.with_a_lock(lock)
        self.assert_refused_untouched(lock)
        self.assertEqual(lock.read_text(), "")

    def test_an_empty_file_with_a_locks_name_deeper_in_a_loops_state_is_undone(self):
        lock = self.state / "artifacts" / "7" / "state.lock"
        self.with_a_lock(lock)
        self.assertEqual(self.restore()[0], 0)
        self.assertEqual(lock.read_text(), "NEW")
        code, text = self.restore(self.undo_archives()[0])
        self.assertEqual((code, lock.read_text()), (0, ""), text)


class WrittenMeanwhile(Fixture):
    """Review of #3802, F3: a program outside the pause writes a target after the undo backup."""

    def restore_while(self, moment: str, write) -> tuple[int, str]:
        """Restore, with ``write`` run once: ``after the backup``, or ``at the swap`` (the first
        rename, once every check before it has passed)."""
        real, done = {"after the backup": (backup, "put_files"),
                      "at the swap": (backup, "_swap_in")}[moment], []
        run = getattr(*real)

        def then(*args, **kw):
            done.append(write())
            return run(*args, **kw)
        with mock.patch.object(*real, then):
            result = self.restore()
        self.assertEqual(len(done), 1)
        return result

    def replaced(self) -> None:
        other = self.state / "other"
        other.write_text("LATE")
        other.replace(self.queue)

    def test_a_target_written_after_the_undo_backup_is_not_overwritten(self):
        backup.create(self.archive)
        writes = {"created": lambda: self.queue.write_text("LATE"),
                  "changed": lambda: self.queue.write_text("LATE"), "replaced": self.replaced}
        for moment in ("after the backup", "at the swap"):
            for how, write in writes.items():
                with self.subTest(how, moment=moment):
                    migrate.marker_path().unlink(missing_ok=True)
                    self.queue.write_text(LIVE)
                    if how == "created":
                        self.queue.unlink()
                    before = self.install()
                    code, text = self.restore_while(moment, write)
                    self.assertEqual(code, 2, text)
                    self.assertIn(f"{self.queue} was written while the restore ran", text)
                    after = self.install()
                    self.assertEqual(after.pop(str(self.queue)), b"LATE")
                    before.pop(str(self.queue), None)
                    for undo in self.undo_archives():
                        after.pop(str(undo))
                        undo.unlink()
                    after.pop(str(migrate.marker_path()), None)   # a swap that began stays paused
                    self.assertEqual(after, before)
                    self.assertEqual("nothing was written" in text, moment == "after the backup")

    def restore_as_it_is_put_in_place(self) -> tuple[int, str]:
        """Restore, with the queue written after the last look at it: once whatever was there is
        out of the way, and just before the restored file takes the name."""
        real, done = os.link, []

        def link(src, dst, *a, **kw):
            if Path(dst) == self.queue and not done:
                self.assertFalse(self.queue.exists())
                done.append(self.queue.write_text("LATE"))
            return real(src, dst, *a, **kw)
        with mock.patch.object(os, "link", link):
            result = self.restore()
        self.assertEqual(len(done), 1)
        return result

    def litter(self) -> list[str]:
        return [p.name for p in self.home.rglob(".*restore-*")]

    def test_one_written_as_the_restored_file_takes_its_name_is_not_overwritten(self):
        """Review of #3802, F3 again: on an empty install, and where a live file was moved aside."""
        backup.create(self.archive)
        for live in (True, False):
            with self.subTest(live_file=live):
                migrate.marker_path().unlink(missing_ok=True)
                self.queue.write_text(LIVE)
                if not live:
                    self.wipe()
                runtime = self.home / "diaktoros-runtime.json"
                before = runtime.read_bytes() if live else None
                code, text = self.restore_as_it_is_put_in_place()
                self.assertEqual(code, 2, text)
                self.assertIn(f"{self.queue} was written while the restore ran", text)
                self.assertEqual(self.queue.read_text(), "LATE")      # nor by the rollback
                self.assertEqual(runtime.read_bytes() if live else runtime.exists() or None, before)
                if live:       # the name is taken, so the original stays aside, and is named
                    [aside] = self.litter()
                    self.assertIn(f"the original is at {self.state / aside}", text)
                    self.assertEqual((self.state / aside).read_text(), LIVE)
                    (self.state / aside).unlink()
                self.assertEqual(self.litter(), [])

    def fail_while(self, name: str, when, write) -> tuple[int, str]:
        """Restore, failing at the queue, with ``write`` run once just before the rollback's
        first ``os.<name>`` call that ``when(src, dst)`` picks."""
        runtime, failed, done = self.home / "diaktoros-runtime.json", [], []
        with tb.swap_fails_once(self.queue, failed):
            real = getattr(os, name)

            def then(src, dst, *a, **kw):
                if failed and not done and when(Path(src), Path(dst)):
                    done.append(write(runtime))
                return real(src, dst, *a, **kw)
            with mock.patch.object(os, name, then):
                result = self.restore()
        self.assertEqual(len(done), 1)
        return result

    def test_one_written_as_the_rollback_puts_the_original_back_is_not_overwritten(self):
        """Review of #3802, F4: before the restored file is taken out, and after."""
        runtime = self.home / "diaktoros-runtime.json"

        def replace(path):
            (other := path.with_name("other")).write_text("LATE")
            os.replace(other, path)
        backup.create(self.archive)
        for name, when, write in (
                ("rename", lambda src, _dst: src == runtime, replace),
                ("link", lambda src, dst: dst == runtime and ".pre-restore-" in src.name,
                 lambda path: path.write_text("LATE"))):
            with self.subTest(name):
                migrate.marker_path().unlink(missing_ok=True)
                runtime.write_text("ORIGINAL")
                self.queue.write_text(LIVE)
                code, text = self.fail_while(name, when, write)
                self.assertEqual(code, 2, text)
                self.assertEqual(runtime.read_text(), "LATE")
                self.assertEqual(self.queue.read_text(), LIVE)
                [aside] = self.litter()
                self.assertIn(f"the original is at {self.home / aside}", text)
                self.assertEqual((self.home / aside).read_text(), "ORIGINAL")
                (self.home / aside).unlink()

    def fail_after(self, target: Path, write) -> tuple[int, str]:
        """Restore, with ``write`` run once ``target`` has been put in, and failing at the next
        look at what was set aside."""
        real, look, done = os.link, restore_undo.require_untouched, []

        def link(src, dst, *a, **kw):
            real(src, dst, *a, **kw)
            if Path(dst) == target and not done:
                done.append(write())

        def untouched(*a):
            if done:
                raise OSError(28, "No space left on device")
            return look(*a)
        with mock.patch.object(os, "link", link), \
                mock.patch.object(restore_undo, "require_untouched", untouched):
            result = self.restore()
        self.assertEqual(len(done), 1)
        return result

    def test_rows_committed_to_the_restored_ledger_outlive_the_rollback(self):
        """Review of #3802, F5. They are in a new ``-wal``, or, once that is written back, in the
        ledger file; with a live ledger there before, or none."""
        good = self.root / "good.tar.gz"
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA journal_mode=WAL")       # as the plugin's; in the backup too
        backup.create(good)
        tb.rewrite_manifest(good, self.archive, lambda manifest: manifest["files"].sort(
            key=lambda entry: entry.get("kind") != "ledger"))
        for live, in_wal in ((True, True), (True, False), (False, True), (False, False)):
            with self.subTest(live=live, in_wal=in_wal):
                migrate.marker_path().unlink(missing_ok=True)
                if not live:
                    self.wipe() if self.queue.exists() else self.db.unlink()
                before = self.db.read_bytes() if live else None
                held = []

                def commit(held=held, in_wal=in_wal):
                    held.append(con := sqlite3.connect(self.db))
                    con.execute("CREATE TABLE late (x)")
                    con.commit()
                    if not in_wal:
                        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                code, text = self.fail_after(self.db, commit)
                self.assertEqual(code, 2, text)
                self.assertIn(f"{self.db} (another program wrote it", text)
                with contextlib.closing(held[0]), contextlib.closing(sqlite3.connect(self.db)) as con:
                    self.assertEqual(con.execute("SELECT count(*) FROM late").fetchone(), (0,))
                kept = {name.partition(".pre-restore-")[0]: self.db.parent / name
                        for name in self.litter()}     # with it, what reading it left beside it
                self.assertEqual(f".{self.db.name}" in kept, live)
                for aside in kept.values():
                    self.assertIn(f"the original is at {aside}", text)
                if live:
                    original = kept[f".{self.db.name}"]
                    self.assertEqual(original.read_bytes(), before)
                    original.replace(self.db)
                for aside in kept.values():
                    aside.unlink(missing_ok=True)

    def test_a_ledger_only_read_since_it_was_restored_is_rolled_back(self):
        good = self.root / "good.tar.gz"
        backup.create(good)
        tb.rewrite_manifest(good, self.archive, lambda manifest: manifest["files"].sort(
            key=lambda entry: entry.get("kind") != "ledger"))
        before, sides = self.db.read_bytes(), [Path(f"{self.db}{end}") for end in ("-wal", "-shm")]
        code, text = self.fail_after(self.db, lambda: [side.touch() for side in sides])
        self.assertEqual(code, 2, text)
        self.assertNotIn("could not be undone", text)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual([side.exists() for side in sides], [False, False])
        self.assertEqual(self.litter(), [])

    def test_a_restored_file_written_since_stays_when_the_restore_is_rolled_back(self):
        runtime = self.home / "diaktoros-runtime.json"
        backup.create(self.archive)
        runtime.write_text("ORIGINAL")
        code, text = self.fail_after(runtime, lambda: runtime.write_text("LATE, in place"))
        self.assertEqual(code, 2, text)
        self.assertEqual(runtime.read_text(), "LATE, in place")
        [aside] = self.litter()
        self.assertIn(f"{runtime} (another program wrote it; the original is at "
                      f"{self.home / aside})", text)
        self.assertEqual((self.home / aside).read_text(), "ORIGINAL")

    def test_an_empty_file_that_only_has_the_name_of_a_wal_is_restored(self):
        """Review of #3802, F6: it is a target like any other, not a ledger's."""
        ordinary = self.state / "ordinary-wal"
        ordinary.write_text(SAVED)
        backup.create(self.archive)
        ordinary.write_text("")
        code, text = self.restore()
        self.assertEqual(code, 0, text)
        self.assertEqual(ordinary.read_text(), SAVED)

    def test_when_two_are_written_during_a_rollback_both_are_kept(self):
        runtime = self.home / "diaktoros-runtime.json"
        backup.create(self.archive)
        runtime.write_text("ORIGINAL")
        real = os.rename

        def rename(src, dst, *a, **kw):
            real(src, dst, *a, **kw)
            if Path(src) == runtime and ".pre-restore-" not in Path(dst).name:
                Path(dst).unlink()
                Path(dst).write_text("FIRST")          # as if it had been at the target
                runtime.write_text("SECOND")
        with tb.swap_fails_once(self.queue, []), mock.patch.object(os, "rename", rename):
            code, text = self.restore()
        self.assertEqual(code, 2, text)
        self.assertEqual(runtime.read_text(), "SECOND")
        kept = {(self.home / name).read_text(): self.home / name for name in self.litter()}
        self.assertEqual(set(kept), {"FIRST", "ORIGINAL"})
        self.assertIn(f"what was there is at {kept['FIRST']}; the original is at "
                      f"{kept['ORIGINAL']}", text)

    def test_another_programs_new_ledger_keeps_its_wal(self):
        backup.create(self.archive)
        self.wipe()
        real, held = os.link, []

        def link(src, dst, *a, **kw):
            if Path(dst) == self.db and not held:
                held.append(con := sqlite3.connect(self.db))
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("CREATE TABLE late (x)")
                con.commit()
            return real(src, dst, *a, **kw)
        with mock.patch.object(os, "link", link):
            code, text = self.restore()
        with contextlib.closing(held[0]):
            self.assertEqual(code, 2, text)
            with contextlib.closing(sqlite3.connect(self.db)) as con:
                self.assertEqual(con.execute("SELECT count(*) FROM late").fetchone(), (0,))
        self.assertEqual(self.litter(), [])

    def test_a_file_that_cannot_be_hard_linked_refuses_before_any_write(self):
        """The staged file (no hard links on this filesystem), or a live one (another user's)."""
        backup.create(self.archive)
        real, before = os.link, self.install()
        for refused in (".queue.json.restore-", "queue.json"):
            def link(src, dst, *a, refused=refused, **kw):
                if Path(src).name.startswith(refused):
                    raise PermissionError(1, "Operation not permitted", str(src))
                return real(src, dst, *a, **kw)
            with self.subTest(refused), mock.patch.object(os, "link", link):
                code, text = self.restore()
                self.assertEqual(code, 2, text)
                self.assertIn("Operation not permitted", text)
                self.assertIn("nothing was written", text)
                for undo in self.undo_archives():
                    undo.unlink()
                self.assertEqual(self.install(), before)
                self.assertIsNone(migrate.migrating())

    def test_a_ledger_row_committed_after_the_undo_backup_is_not_lost(self):
        """A commit goes to the ledger's ``-wal`` first and leaves the ledger file as it was."""
        ledger = self.db
        backup.create(self.archive)
        for earlier in (False, True):       # a ``-wal`` with rows the undo backup does hold
            with self.subTest(wal_before=earlier), \
                    contextlib.closing(sqlite3.connect(ledger)) as con:
                migrate.marker_path().unlink(missing_ok=True)
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("CREATE TABLE IF NOT EXISTS late (x)")
                con.commit()
                if not earlier:
                    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")

                def commit():
                    con.execute("INSERT INTO late VALUES (1)")
                    con.commit()
                rows = con.execute("SELECT count(*) FROM late").fetchone()[0]
                code, text = self.restore_while("at the swap", commit)
                self.assertEqual(code, 2, text)
                self.assertIn(f"{ledger}-wal was written while the restore ran", text)
                with contextlib.closing(sqlite3.connect(ledger)) as again:
                    self.assertEqual(again.execute("SELECT count(*) FROM late").fetchone()[0],
                                     rows + 1)

    def test_what_is_written_through_an_open_file_once_it_is_set_aside_is_not_lost(self):
        """Review of #3802, F7: a commit through a connection from before the restore, and a
        write to a plain file, just before the restored ledger goes in."""
        with contextlib.closing(sqlite3.connect(self.db)) as con, self.queue.open("a") as queue:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE late (x)")
            con.commit()
            backup.create(self.archive)
            row = lambda: (con.execute("INSERT INTO late VALUES (1)"), con.commit())  # noqa: E731
            line = lambda: (queue.write("LATE"), queue.flush())                       # noqa: E731
            for write, named in ((row, f"{self.db}-wal"), (line, self.queue)):
                with self.subTest(named):
                    migrate.marker_path().unlink(missing_ok=True)
                    real, done = restore_undo.require_untouched, []

                    def look(*a, real=real, done=done, write=write):
                        if not done:
                            self.assertFalse(self.db.exists())
                            done.append(write())
                        return real(*a)
                    with mock.patch.object(restore_undo, "require_untouched", look):
                        code, text = self.restore()
                    self.assertEqual((len(done), code), (1, 2), text)
                    self.assertIn(f"{named} was written while the restore ran", text)
                    self.assertEqual(self.litter(), [])
            self.assertTrue(self.queue.read_text().endswith("LATE"))
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM late").fetchone(), (1,))

    def test_a_connection_from_before_the_restore_cannot_write_after_it(self):
        """#3833: it reported a commit, which was lost or put old pages over the restored rows.
        ``late`` writes once the restore is done, ``waiting`` as the restored ledger goes in."""
        program = (
            "import sqlite3, sys\ncon = sqlite3.connect(sys.argv[1])\n"
            "if sys.argv[2] == 'used':\n    con.execute('SELECT * FROM rows').fetchall()\n"
            "print(1, flush=True)\ninput()\ntry:\n"
            "    con.execute('INSERT INTO rows VALUES (99)')\n    con.commit()\n"
            "    print('committed')\nexcept sqlite3.Error as exc:\n    print(exc)\n"
            "finally:\n    con.close()\n")
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE rows (x)")
            con.executemany("INSERT INTO rows VALUES (?)", [(n,) for n in range(5000)])
            con.commit()
        backup.create(self.archive)
        for use in ("unused", "used", "used, with rows in the -wal"):
            for when in ("late", "waiting"):
                with self.subTest(use=use, when=when), subprocess.Popen(
                        [sys.executable, "-c", program, str(self.db), use.partition(",")[0]],
                        text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as other:
                    migrate.marker_path().unlink(missing_ok=True)
                    other.stdout.readline()
                    if "-wal" in use:
                        with contextlib.closing(sqlite3.connect(self.db)) as con:
                            con.execute("DELETE FROM rows")
                            con.commit()
                    real, said = os.link, []

                    def link(src, dst, *a, real=real, said=said, other=other, when=when, **kw):
                        real(src, dst, *a, **kw)
                        if when == "waiting" and Path(dst) == self.db:
                            said.append(other.communicate("\n")[0])
                    with mock.patch.object(os, "link", link):
                        code, text = self.restore()
                    said = said or [other.communicate("\n")[0]]
                    self.assertEqual(code, 0, text)
                    self.assertIn("file is not a database", said[0])
                    with contextlib.closing(sqlite3.connect(self.db)) as con:
                        self.assertEqual(con.execute("SELECT count(*), max(x) FROM rows").fetchone(),
                                         (5000, 4999))
                        self.assertEqual(con.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_a_commit_while_the_old_ledger_is_blanked_stops_the_restore(self):
        """#3838: it was reported, and in no file afterwards. ``at``: the header it comes before.
        ``reset``: the commit starts the ``-wal`` over, so it does not grow, or was empty.
        ``then``: it is copied into the ledger at once, page 1 too (review of #3864, F1)."""
        backup.create(self.archive)
        cases = [(at, reset, then) for at in range(3) for reset in ("", "RESTART", "TRUNCATE")
                 for then in ("", "PASSIVE", "TRUNCATE")
                 if (reset, then) != ("TRUNCATE", "TRUNCATE")]      # #3870
        for row, (at, reset, then) in enumerate(cases):
            with self.subTest(at=at, reset=reset, then=then):
                def write(con, row=row, then=then):
                    con.execute(f"CREATE TABLE late{row} (x)")
                    con.execute(f"INSERT INTO late{row} VALUES (?)", (row,))
                    con.commit()
                    if then:
                        con.execute(f"PRAGMA wal_checkpoint({then})").fetchall()
                self.assert_late_commit_kept(at, reset, write, f"SELECT x FROM late{row}", [(row,)],
                                             read=not then)

    def test_a_small_commit_while_the_old_ledger_is_blanked_stops_the_restore(self):
        """Review of #3864, F2: it changed only the first bytes of a ``-wal`` it started over."""
        backup.create(self.archive)
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE late (x)")
            con.executemany("INSERT INTO late VALUES (?)", [(1,), (99,)])
            con.commit()

        def delete(con):
            con.execute("DELETE FROM late WHERE x = 99")
            con.commit()

        def insert(con):
            con.execute("INSERT INTO late VALUES (99)")
            con.commit()
        for at in range(3):
            for last, write, rows in ((delete, insert, [(1,), (99,)]), (insert, delete, [(1,)])):
                with self.subTest(at=at, rows=rows):
                    self.assert_late_commit_kept(at, "RESTART", write, "SELECT x FROM late", rows,
                                                 before=last)

    @contextlib.contextmanager
    def read_before_rollback(self, con):
        """``con`` reads the ledger while it is blank: SQLite refuses, but has rebuilt the ``-shm``
        from the blank ``-wal`` (review of #3864, F4)."""
        real = restore_undo.roll_back

        def roll_back(*a, **kw):
            with contextlib.suppress(sqlite3.DatabaseError):
                con.execute("SELECT count(*) FROM sqlite_master").fetchall()
            return real(*a, **kw)
        with mock.patch.object(restore_undo, "roll_back", roll_back) if con \
                else contextlib.nullcontext():
            yield

    def assert_late_commit_kept(self, at, reset, write, query, rows, before=None, read=False) -> None:
        """``write`` commits as the header ``at`` is about to be blanked: the restore stops, and
        the live ledger has the rows, also once every connection is closed."""
        migrate.marker_path().unlink(missing_ok=True)
        real, opened = Path.open, []
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA secure_delete=OFF")      # else a small commit is not small
            if before:
                con.execute("PRAGMA wal_checkpoint(RESTART)").fetchall()
                before(con)
            else:
                con.execute("CREATE TABLE IF NOT EXISTS other (x)")
                con.execute("INSERT INTO other VALUES (1)")
                con.commit()
            if reset:
                con.execute(f"PRAGMA wal_checkpoint({reset})").fetchall()

            def late(path, mode="r", *a, **kw):
                if mode == "r+b":
                    opened.append(path)
                    if len(opened) == at + 1:
                        write(con)
                return real(path, mode, *a, **kw)
            with mock.patch.object(Path, "open", late), self.read_before_rollback(con if read else None):
                code, text = self.restore()
            self.assertEqual(code, 2, text)
            self.assertIn(f"{self.db} was written while the restore ran", text)
            self.assertNotIn("could not be undone", text)
            self.assertEqual(con.execute(query).fetchall(), rows)
        with contextlib.closing(sqlite3.connect(self.db)) as new:
            self.assertEqual(new.execute(query).fetchall(), rows)
            self.assertEqual(new.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertEqual(self.litter(), [])

    def test_a_ledger_that_was_blanked_is_put_back_whole(self):
        backup.create(self.archive)
        for row, read in enumerate((False, True)):
            migrate.marker_path().unlink(missing_ok=True)
            with self.subTest(read=read), contextlib.closing(sqlite3.connect(self.db)) as con:
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("CREATE TABLE IF NOT EXISTS late (x)")
                con.execute("INSERT INTO late VALUES (?)", (row,))
                con.commit()
                before = [Path(f"{self.db}{end}").read_bytes() for end in ("", "-wal")]
                with tb.swap_fails_once(self.db, []), self.read_before_rollback(con if read else None):
                    code, text = self.restore()
                self.assertEqual(code, 2, text)
                self.assertEqual(before, [Path(f"{self.db}{end}").read_bytes()
                                          for end in ("", "-wal")])
                con.execute("INSERT INTO late VALUES (9)")
                con.commit()
            with contextlib.closing(sqlite3.connect(self.db)) as con:
                self.assertEqual(con.execute("SELECT x FROM late WHERE x < 9").fetchall(),
                                 [(n,) for n in range(row + 1)])
                self.assertEqual(con.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        self.assertEqual(self.litter(), [])

    def test_a_commit_copied_into_the_ledger_before_the_rollback_is_not_put_back_over(self):
        """A checkpoint just before the ``-shm`` is blanked gave the ledger its header again, so the
        program goes on: what was in the ``-wal`` then is older than the ledger now."""
        backup.create(self.archive)
        real, back, opened = Path.open, restore_undo.roll_back, []
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE other (x)")
            con.commit()

            def late(path, mode="r", *a, **kw):
                if mode == "r+b":
                    opened.append(path)
                    if len(opened) == 3:
                        con.execute("CREATE TABLE late (x)")
                        con.commit()
                        con.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchall()
                return real(path, mode, *a, **kw)

            def roll_back(*a, **kw):
                con.execute("INSERT INTO late VALUES (1)")
                con.commit()
                con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
                return back(*a, **kw)
            with mock.patch.object(Path, "open", late), \
                    mock.patch.object(restore_undo, "roll_back", roll_back):
                code, text = self.restore()
            self.assertEqual(code, 2, text)
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT x FROM late").fetchall(), [(1,)])
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_the_old_ledger_used_during_a_rollback_keeps_its_rows(self):
        """``at``: the header the use comes before, as each is written back. The transaction was
        open before: SQLite does not refuse it at its commit. The others found by a random test: a
        commit started the ``-wal`` over once the ledger had its header, a checkpoint emptied it."""
        backup.create(self.archive)

        def insert(con):
            with contextlib.suppress(sqlite3.DatabaseError):      # where it is refused, not reported
                con.execute("INSERT INTO late VALUES (99)")
                con.commit()
                return [(99,)]
            return []

        def empty(con):
            con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            return []

        def commit(con):
            con.commit()
            return [(99,)]
        for row, (use, at) in enumerate([(commit, 0), *((use, at) for use in (insert, empty)
                                                        for at in range(4))]):
            migrate.marker_path().unlink(missing_ok=True)
            with self.subTest(use=use.__name__, at=at), \
                    contextlib.closing(sqlite3.connect(self.db)) as con:
                con.execute("PRAGMA journal_mode=WAL")
                con.execute("CREATE TABLE IF NOT EXISTS late (x)")
                con.execute("DELETE FROM late")
                con.execute("INSERT INTO late VALUES (?)", (row,))
                con.commit()
                if use is commit:
                    con.execute("INSERT INTO late VALUES (99)")
                real, back, opened, rows = Path.open, restore_undo.roll_back, [], [(row,)]

                def used(path, mode="r", *a, real=real, opened=opened, rows=rows, con=con, use=use,
                         at=at, **kw):
                    if mode == "r+b" and opened:
                        opened.append(path)
                        if len(opened) == at + 2:
                            rows.extend(use(con))
                    return real(path, mode, *a, **kw)

                def roll_back(*a, back=back, opened=opened, **kw):
                    opened.append(None)
                    return back(*a, **kw)
                with mock.patch.object(Path, "open", used), tb.swap_fails_once(self.db, []), \
                        mock.patch.object(restore_undo, "roll_back", roll_back):
                    code, text = self.restore()
                self.assertEqual(code, 2, text)
                self.assertGreater(len(opened), at + 1)
                con.close()
                with contextlib.closing(sqlite3.connect(self.db)) as con:
                    self.assertEqual(con.execute("SELECT x FROM late").fetchall(), rows)
                    self.assertEqual(con.execute("PRAGMA integrity_check").fetchall(), [("ok",)])

    def test_a_ledger_whose_header_cannot_be_written_back_is_named_and_the_rest_put_back(self):
        backup.create(self.archive)
        runtime = self.home / "diaktoros-runtime.json"
        runtime.write_text("LIVE")
        real, opened = Path.open, []

        def full(path, mode="r", *a, **kw):
            if mode == "r+b":
                opened.append(path)
                if opened.count(path) > 1:
                    raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, mode, *a, **kw)
        with mock.patch.object(Path, "open", full), tb.swap_fails_once(self.db, []):
            code, text = self.restore()
        self.assertEqual((code, runtime.read_text()), (2, "LIVE"), text)
        self.assertIn(f"could not be undone for: {self.db} (", text)
        self.assertIn("No space left on device; its header is blank now, and the newest pre-restore "
                      f"backup in {backup.backups_dir()} holds its rows; the original is at "
                      f"{opened[0]})", text)
        self.assertEqual(len(self.undo_archives()), 1)
        self.assertTrue(opened[0].exists())

    def test_a_ledger_in_use_and_not_written_is_restored_and_undone(self):
        """Its ``-wal`` alone does not refuse the restore: the undo backup holds those rows. Nor
        does the empty one that reading a ledger leaves."""
        ledger = self.db
        backup.create(self.archive)
        with contextlib.closing(sqlite3.connect(ledger)) as con:
            con.execute("PRAGMA journal_mode=WAL")
        code, text = self.restore_while("at the swap", Path(f"{ledger}-wal").touch)
        self.assertEqual(code, 0, text)
        migrate.marker_path().unlink(missing_ok=True)
        self.undo_archives()[0].unlink()
        with contextlib.closing(sqlite3.connect(ledger)) as con:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE late (x)")
            con.commit()
            self.assertGreater(Path(f"{ledger}-wal").stat().st_size, 0)
            code, text = self.restore()
        self.assertEqual(code, 0, text)
        code, text = self.restore(self.undo_archives()[0])
        self.assertEqual(code, 0, text)
        with contextlib.closing(sqlite3.connect(ledger)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM late").fetchone(), (0,))

    def test_one_that_appears_on_an_empty_install_is_not_overwritten(self):
        """No undo backup is taken there, so nothing else would hold it."""
        backup.create(self.archive)
        self.wipe()
        code, text = self.restore_while("after the backup", lambda: self.queue.write_text("LATE"))
        self.assertEqual(code, 2, text)
        self.assertIn("nothing was written", text)
        self.assertEqual(self.queue.read_text(), "LATE")
        self.assertFalse(self.config.exists())
        self.assertEqual(self.undo_archives(), [])


class ListedTwice(Fixture):
    """Review of #3802, F9: a backup lists a file once for each loop whose ``state_dir`` holds it,
    so its second copy was compared with the live file the first had replaced, and refused."""

    def test_a_backup_that_lists_a_file_twice_is_restored_and_undone(self):
        one, state = json.loads(self.config.read_text()), self.home / "state"
        with contextlib.closing(sqlite3.connect(self.db)) as con:
            con.execute("PRAGMA journal_mode=WAL")        # as the plugin's
        ledger = self.db.read_bytes()
        for layout, first, second in (
                ("the same state_dir", self.state, self.state),
                ("one inside the other", self.state, self.state.parent),
                ("the state directory itself", state, None)):
            for wiped in (False, True):
                with self.subTest(layout, wiped=wiped):
                    for path in (migrate.marker_path(), Path(f"{self.db}-wal"), Path(f"{self.db}-shm")):
                        path.unlink(missing_ok=True)
                    self.db.write_bytes(ledger)
                    self.queue.write_text(SAVED)
                    self.config.write_text(json.dumps({**one, "state_dir": str(first)}))
                    other = self.config.with_name("two.json")
                    if second is not None:
                        other.write_text(json.dumps({**one, "id": "two", "repo": "owner/two",
                                                     "state_dir": str(second)}))
                    self.archive.unlink(missing_ok=True)
                    # A ledger in use has its ``-wal`` there, and a backup of ``state/`` lists it.
                    with contextlib.closing(sqlite3.connect(self.db)) as con:
                        con.execute("INSERT INTO runs (repo) VALUES ('late')")
                        con.commit()
                        rows = con.execute("SELECT count(*) FROM runs").fetchone()
                        backup.create(self.archive)
                    keys = [backup._path_key(entry["path"])
                            for entry in backup.read_manifest(self.archive)["files"]]
                    self.assertLess(len(set(keys)), len(keys))
                    self.queue.write_text(LIVE)
                    if wiped:
                        for path in (self.queue, self.db, self.config, other):
                            path.unlink(missing_ok=True)
                    code, text = self.restore()
                    self.assertEqual(code, 0, text)
                    self.assertEqual(self.queue.read_text(), SAVED)
                    with contextlib.closing(sqlite3.connect(self.db)) as con:
                        self.assertEqual(con.execute("SELECT count(*) FROM runs").fetchone(), rows)
                    for undo in self.undo_archives():
                        if not wiped:
                            code, text = self.restore(undo)
                            self.assertEqual((code, self.queue.read_text()), (0, LIVE), text)
                    for undo in self.undo_archives():
                        undo.unlink()
                    other.unlink(missing_ok=True)

    def test_an_undo_in_the_state_directory_itself_leaves_the_install_as_paused_as_it_was(self):
        """#3834: the undo archive holds the marker of the restore it was taken in, and putting it
        back left the install paused. A pause that a migration left is kept."""
        self.config.write_text(json.dumps({**json.loads(self.config.read_text()),
                                           "state_dir": str(self.home / "state")}))
        backup.create(self.archive)
        left = {"pid": 1, "started": 1.0}
        for interrupted in (None, left):
            with self.subTest(interrupted=interrupted):
                self.queue.write_text(LIVE)
                if interrupted:
                    migrate.marker_path().write_text(json.dumps(interrupted))
                self.assertEqual(self.restore()[0], 0)
                self.assertIsNone(migrate.migrating())
                [undo] = self.undo_archives()
                self.assertIn(str(migrate.marker_path()),
                              [entry["path"] for entry in backup.read_manifest(undo)["files"]])
                code, text = self.restore(undo)
                self.assertEqual(self.queue.read_text(), LIVE)
                self.assertEqual(code, 1 if interrupted else 0, text)
                self.assertEqual("NOT FINISHED" in text, bool(interrupted))
                paused = migrate.migrating()
                self.assertEqual(paused and {key: paused[key] for key in left}, interrupted)
                for path in (migrate.marker_path(), *self.undo_archives()):
                    path.unlink(missing_ok=True)

    def test_a_marker_an_archive_kept_does_not_refuse_the_restore_over_another_pause(self):
        """Review of #3852: ``migrating.left`` is in an archive taken over an interrupted
        migration, and this restore makes that name itself when it finds another one."""
        now = self.config.read_text()
        self.config.write_text(json.dumps({**json.loads(now), "state_dir": str(self.home / "state")}))
        migrate.marker_path().write_text(json.dumps({"pid": 1, "started": 1.0}))
        with migrate.hold() as left:
            backup.create(self.archive, held=True, half_moved=left)
        self.assertIn(str(migrate._kept_path()),
                      [entry["path"] for entry in backup.read_manifest(self.archive)["files"]])
        self.config.write_text(now)
        self.queue.write_text(LIVE)
        migrate.marker_path().write_text(json.dumps({"pid": 2, "started": 2.0}))
        code, text = self.restore()
        self.assertEqual((code, self.queue.read_text()), (1, SAVED), text)
        self.assertEqual(migrate.migrating()["pid"], 1)


if __name__ == "__main__":
    unittest.main()
