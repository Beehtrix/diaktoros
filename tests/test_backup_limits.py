"""An archive is refused for how much it holds, by every path that reads one (#3537).

``backup --verify``, the dry run and the real restore ask the same limits (``backup_limits``):
the manifest's size and the number of files it names, one member's expanded size and the total,
the decompressed stream, and an archived loop file. Each refusal names the limit and the size
found, and comes before the thing is expanded. The limits are lowered here instead of building
archives of many gigabytes.
"""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import gzip
import io
import sys
import tarfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_backup as tb  # noqa: E402
from diaktoros import cli, config  # noqa: E402
from diaktoros.state import backup, backup_limits  # noqa: E402


class Fixture(tb.Base):
    def setUp(self):
        super().setUp()
        self.out = self.root / "b.tar.gz"
        backup.create(self.out)
        self.queue = self.state / "queue.json"
        self.queue.write_text('{"changed since": 1}')

    def low(self, **limits):
        for name, value in limits.items():
            patch = mock.patch.object(backup_limits, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def every_path(self, archive: Path, saying: str):
        """``backup --verify``, the dry run and the restore each refuse with ``saying``, and the
        live file is as it was."""
        for what, run in (("verify", lambda: self.run_cmd(cli.cmd_backup, out=None, verify=str(archive))),
                          ("dry run", lambda: self.run_cmd(cli.cmd_restore, file=str(archive),
                                                           dry_run=True, force=True)),
                          ("restore", lambda: self.run_cmd(cli.cmd_restore, file=str(archive),
                                                           dry_run=False, force=True))):
            with self.subTest(path=what):
                code, text = run()
                self.assertEqual(code, 2, text)
                self.assertIn(saying, text)
        self.assertEqual(self.queue.read_text(), '{"changed since": 1}')

    def member_of(self, path: Path) -> tarfile.TarInfo:
        manifest = backup.read_manifest(self.out)
        name = next(entry["member"] for entry in manifest["files"] if entry["path"] == str(path))
        with tarfile.open(self.out) as tar:
            return tar.getmember(name)

    def largest(self) -> tuple[str, tarfile.TarInfo]:
        """The path and member of the archive's largest file; no other is as large."""
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            held = sorted(((tar.getmember(entry["member"]), entry["path"])
                           for entry in manifest["files"]), key=lambda pair: pair[0].size)
        self.assertGreater(held[-1][0].size, held[-2][0].size)
        return held[-1][1], held[-1][0]

    def nothing_expanded(self):
        """Fail the test if a member is read out of the archive."""
        def refuse(*args, **kwargs):
            raise AssertionError("a member was expanded")
        for target, name in ((backup.shutil, "copyfileobj"), (backup, "_stage")):
            patch = mock.patch.object(target, name, refuse)
            patch.start()
            self.addCleanup(patch.stop)


class TheManifest(Fixture):
    def test_a_manifest_over_its_limit_is_refused_before_it_is_parsed(self):
        with tarfile.open(self.out) as tar:
            held = tar.getmember(backup.MANIFEST).size
        self.low(MANIFEST_MAX=held - 1)
        with mock.patch.object(backup_limits.json, "load", side_effect=AssertionError("parsed")):
            self.every_path(self.out, f"{self.out}: its manifest is {backup_limits.size(held)}, over "
                                      f"the limit of {backup_limits.size(held - 1)}")

    def test_a_manifest_at_its_limit_is_read(self):
        with tarfile.open(self.out) as tar:
            self.low(MANIFEST_MAX=tar.getmember(backup.MANIFEST).size)
        self.assertEqual(self.run_cmd(cli.cmd_backup, out=None, verify=str(self.out))[0], 0)

    def test_a_manifest_that_names_too_many_files_is_refused(self):
        count = len(backup.read_manifest(self.out)["files"])
        self.low(FILES_MAX=count - 1)
        self.every_path(self.out, f"{self.out}: its manifest names {count} files, over the limit "
                                  f"of {count - 1}")
        self.low(FILES_MAX=count)
        self.assertEqual(self.run_cmd(cli.cmd_backup, out=None, verify=str(self.out))[0], 0)


class WhatItExpandsTo(Fixture):
    def test_one_member_over_its_limit_is_refused_before_anything_is_expanded(self):
        path, member = self.largest()
        self.low(MEMBER_MAX=member.size - 1)
        self.nothing_expanded()
        self.every_path(self.out, f"{path}: member {member.name} is {backup_limits.size(member.size)}"
                                  f", over the limit of {backup_limits.size(member.size - 1)}")

    def test_all_members_over_the_total_are_refused_before_anything_is_expanded(self):
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            total = sum(tar.getmember(entry["member"]).size for entry in manifest["files"])
        self.low(TOTAL_MAX=total - 1)
        self.nothing_expanded()
        self.every_path(self.out, f"what the archive expands to is {backup_limits.size(total)}, "
                                  f"over the limit of {backup_limits.size(total - 1)}")

    def test_at_the_limits_the_archive_restores(self):
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            sizes = [tar.getmember(entry["member"]).size for entry in manifest["files"]]
        self.low(MEMBER_MAX=max(sizes), TOTAL_MAX=sum(sizes))
        code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=False, force=True)
        self.assertEqual(code, 0, text)
        self.assertNotEqual(self.queue.read_text(), '{"changed since": 1}')

    def test_a_member_named_twice_counts_once(self):
        twice = self.root / "twice.tar.gz"
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            total = sum(tar.getmember(entry["member"]).size for entry in manifest["files"])
        tb.rewrite_manifest(self.out, twice, lambda m: m["files"].extend(
            [dict(entry) for entry in m["files"]]))
        self.low(TOTAL_MAX=total)
        self.assertEqual(backup.verify(twice)[1], [])

    def test_the_restores_own_staging_asks_too(self):
        """The restore reads the archive back first (``verify``); its staging does not rely on
        that having been the same file."""
        path, member = self.largest()
        read = backup.verify(self.out)
        self.low(MEMBER_MAX=member.size - 1)
        with mock.patch.object(backup, "verify", return_value=read):
            code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=False, force=True)
        self.assertEqual(code, 2, text)
        self.assertIn(f"cannot restore: {path}: member {member.name} is "
                      f"{backup_limits.size(member.size)}, over the limit of", text)
        self.assertIn("nothing was written", text)
        self.assertEqual(self.queue.read_text(), '{"changed since": 1}')

    def test_what_follows_the_last_member_is_counted_as_it_is_read(self):
        """A tar ends at its end-of-archive blocks; the gzip stream need not."""
        padded = self.root / "padded.tar.gz"
        plain = gzip.decompress(self.out.read_bytes())
        padded.write_bytes(gzip.compress(plain + bytes(4 * backup_limits.MIB)))
        self.assertLess(padded.stat().st_size, self.out.stat().st_size + 64 * 1024)
        self.assertEqual(backup.verify(padded)[1], [], "read to its end, within the limit")
        manifest = backup.read_manifest(self.out)
        with tarfile.open(self.out) as tar:
            total = sum(tar.getmember(entry["member"]).size for entry in manifest["files"])
            described = tar.getmember(backup.MANIFEST).size
        self.low(TOTAL_MAX=total, MANIFEST_MAX=described, FILES_MAX=len(manifest["files"]))
        limit = backup_limits.stream_max()
        self.assertEqual(limit, total + described + 2048 * len(manifest["files"]) + backup_limits.MIB)
        self.assertLess(len(plain), limit)
        self.assertEqual(backup.verify(self.out)[1], [])
        read, problems = backup.verify(padded)
        self.assertEqual(len(problems), 1, problems)
        self.assertRegex(problems[0], rf"^the archive's decompressed stream is .* bytes\), over the "
                                      rf"limit of .*\({limit} bytes\)$")
        self.every_path(padded, "the archive's decompressed stream is ")

    def test_the_audits_archive_a_small_file_that_expands_a_thousandfold(self):
        """#3537 as reproduced: some 32 KiB holding a 32 MiB member."""
        bomb = self.root / "bomb.tar.gz"
        manifest = backup.read_manifest(self.out)
        manifest["files"] = [{"path": str(self.queue), "member": "files/0", "kind": "file"}]
        with tarfile.open(bomb, "w:gz") as tar:
            data = backup.json.dumps(manifest).encode()
            info = tarfile.TarInfo(backup.MANIFEST)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            info = tarfile.TarInfo("files/0")
            info.size = 32 * backup_limits.MIB
            tar.addfile(info, io.BytesIO(bytes(info.size)))
        self.assertLess(bomb.stat().st_size, 64 * 1024)
        self.low(MEMBER_MAX=16 * backup_limits.MIB)
        self.nothing_expanded()
        self.every_path(bomb, f"{self.queue}: member files/0 is 32.0 MiB (33554432 bytes), over "
                              "the limit of 16.0 MiB (16777216 bytes)")


class ALoopFile(Fixture):
    def test_an_archived_loop_file_over_its_limit_is_refused_and_not_read(self):
        loop_file = config.config_dir() / "one.json"
        held = self.member_of(loop_file).size
        self.low(LOOP_FILE_MAX=held - 1)
        for dry_run in (True, False):
            code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=dry_run, force=True)
            self.assertEqual(code, 2, text)
            self.assertIn(f"{loop_file}: the archive's loop file does not load (it is {held} bytes, "
                          f"over the limit of {held - 1} bytes)", text)
        self.assertEqual(self.queue.read_text(), '{"changed since": 1}')
        self.low(LOOP_FILE_MAX=held)
        code, text = self.run_cmd(cli.cmd_restore, file=str(self.out), dry_run=True, force=True)
        self.assertEqual(code, 0, text)


class TheLimits(unittest.TestCase):
    def test_a_size_is_said_as_a_person_reads_it_with_the_exact_figure(self):
        for count, said in ((0, "0 bytes"), (1023, "1023 bytes"), (1024, "1.0 KiB (1024 bytes)"),
                            (3 * backup_limits.MIB // 2, "1.5 MiB (1572864 bytes)"),
                            (64 * backup_limits.GIB, "64.0 GiB (68719476736 bytes)")):
            self.assertEqual(backup_limits.size(count), said)

    def test_the_limits_admit_an_older_archive_with_a_workspace_builds_caches(self):
        """How they were chosen (see the module): 8 GiB of cache a loop, in files of 240 MiB per
        7,206, several loops over."""
        cache, loops = 8 * backup_limits.GIB, 4
        files = loops * cache // (240 * backup_limits.MIB) * 7206
        self.assertGreaterEqual(backup_limits.TOTAL_MAX, loops * cache * 2)
        self.assertGreaterEqual(backup_limits.MEMBER_MAX, cache * 2)
        self.assertGreaterEqual(backup_limits.FILES_MAX, files)
        self.assertGreaterEqual(backup_limits.MANIFEST_MAX, backup_limits.FILES_MAX * 250)


if __name__ == "__main__":
    unittest.main()
