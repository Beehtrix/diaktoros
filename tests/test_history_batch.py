"""``hermes dk history --since DATE --out DIR``: every merged PR with a turn since a date, one
file each, exactly as ``--pr N`` prints it. On ``test_history``'s fixture: PR 7 merged (its
whole cycle), PR 8 still open, PR 6 worked on only before the window."""
from __future__ import annotations

import _home_guard  # noqa: F401  first import: temp HOME/HERMES_HOME (tests/_home_guard.py)
import argparse
import errno
import io
import json
import os
import resource
import stat
import struct
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fixer_gating as fg  # noqa: E402
import test_history as th  # noqa: E402
from diaktoros import cli, config, gh, history_batch, util  # noqa: E402
from diaktoros.state import ledger  # noqa: E402

SINCE = "2026-09-21"                               # th.T is 2026-09-21 14:13 UTC
OPEN = {"number": 8, "state": "open", "merged_at": None}


class Batch(fg.Base):
    # The fixture's helpers, borrowed so test_history's own tests do not run twice.
    run_row, insert, cycle = th.History.run_row, th.History.insert, th.History.cycle

    def setUp(self):
        super().setUp()
        self.db = th.run_supervisor.production_ledger()
        self.sup = th.run_supervisor.Supervisor(self.db)
        self.reads, self.out = [], self.root / "cycles"

    def other_pr(self, number, at, seat="reviewer", head=th.A):
        delivery = f"{seat}:{number}:{at}"
        with mock.patch.object(self.sup, "_spawn"):
            self.sup.submit(delivery, fg.REPO, number, head, seat)
        with ledger.connect(self.db) as con:
            con.execute("UPDATE runs SET state='succeeded', created=?, launch_intent=?, "
                        "finished=? WHERE delivery=?", (at, at, at + 60, delivery))

    def github(self):
        def fetch(_loop, path, *_a, **_k):
            self.reads.append(path)
            return (OPEN if path.endswith("/8") else th.PR), ""
        empty = mock.Mock(return_value=([], ""))
        return mock.patch.multiple(gh, fetch=fetch, reviews_read=empty, pr_commits_read=empty,
                                   issue_comments_read=empty)

    def run_cli(self, *argv):
        ctx = type("Ctx", (), {"register_cli_command": lambda s, n, h, setup, **k:
                               setattr(s, "setup", setup)})()
        cli.register_cli(ctx, settings={})
        parser = argparse.ArgumentParser(prog="hermes dk")
        ctx.setup(parser)
        args = parser.parse_args(["history", *argv])
        out = io.StringIO()
        with self.github(), redirect_stdout(out):
            rc = args.func(args)
        return rc, out.getvalue()

    def test_every_merged_pr_since_the_date_gets_its_own_file(self):
        self.cycle()
        self.other_pr(8, th.T + 700)
        self.other_pr(6, th.T - 3 * 86400)             # before the window: not listed at all
        rc, out = self.run_cli("--since", SINCE, "--out", str(self.out), "--format", "json")
        self.assertEqual(rc, 0)
        self.assertIn("wrote pr-7.json (#7)", out)
        self.assertIn("skipped #8: not merged (open)", out)
        self.assertNotIn("#6", out)
        self.assertIn("1 cycle(s) written", out)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["pr-7.json"])
        data = json.loads((self.out / "pr-7.json").read_text())
        self.assertEqual((data["schema"], data["pr"], len(data["rounds"])), (1, 7, 2))
        rc, single = th.History.run_cli(self, "--format", "json")      # same as --pr 7 prints
        self.assertEqual((self.out / "pr-7.json").read_text(), single)

    def test_each_file_is_byte_for_byte_what_pr_n_prints(self):
        self.cycle()
        for fmt, suffix in (("markdown", "md"), ("text", "txt"), ("json", "json")):
            with self.subTest(fmt=fmt):
                rc, _out = self.run_cli("--since", SINCE, "--out", str(self.out), "--format", fmt)
                self.assertEqual(rc, 0)
                rc, single = th.History.run_cli(self, "--format", fmt)
                self.assertEqual((self.out / f"pr-7.{suffix}").read_text(), single)   # #2174

    def test_markdown_and_offline(self):
        self.cycle()
        self.other_pr(8, th.T + 700)
        rc, out = self.run_cli("--since", SINCE, "--out", str(self.out), "--format", "markdown",
                               "--offline")
        self.assertEqual(rc, 0)
        self.assertEqual(self.reads, [])
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["pr-7.md", "pr-8.md"])
        self.assertIn("merge state not read, so a PR was written whether it merged or not\n", out)
        self.assertTrue((self.out / "pr-7.md").read_text().startswith("# Review history of"))

    def test_nothing_in_the_window_writes_nothing(self):
        rc, out = self.run_cli("--since", "1d", "--out", str(self.out))
        self.assertEqual(rc, 0)
        self.assertIn("nothing written", out)
        self.assertFalse(self.out.exists())
        self.assertEqual(history_batch.prs_since(self.root / "absent.sqlite", fg.REPO, 0),
                         ([], "no run ledger"))

    def test_issue_seat_turns_are_not_exported_as_prs(self):
        """#2179: triage and issue_fixer rows carry an issue number in ``pr``; none is a PR."""
        self.cycle()
        self.other_pr(9, th.T + 900, "triage", config.TRIAGE_HEAD)
        self.other_pr(10, th.T + 950, "issue_fixer", config.TRIAGE_HEAD)
        rc, out = self.run_cli("--since", SINCE, "--out", str(self.out), "--offline")
        self.assertEqual(rc, 0, out)
        self.assertNotRegex(out, r"#(9|10)\b")
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["pr-7.txt"])
        self.assertEqual(self.run_cli("--since", SINCE, "--out", str(self.out))[0], 0)
        self.assertEqual([p for p in self.reads if p.endswith(("/9", "/10"))], [])

    def test_an_unreadable_ledger_is_not_an_empty_window(self):
        """#2181: a corrupt ledger, or a directory at its path, is an unknown window: exit 2."""
        for make in (lambda: self.db.write_bytes(b"not a database" * 100), self.db.mkdir):
            self.db.unlink(missing_ok=True)
            make()
            rc, out = self.run_cli("--since", SINCE, "--out", str(self.out))
            self.assertEqual((rc, "window is unknown" in out, "no merged PR" in out), (2, True, False))

    def test_a_bad_flag_set_exits_2(self):
        for argv in ((), ("--pr", "7", "--since", "7d", "--out", "x"), ("--since", "7d"),
                     ("--pr", "7", "--out", "x"), ("--since", "soon", "--out", "x")):
            rc, out = self.run_cli(*argv)
            self.assertEqual(rc, 2, argv)
        self.assertIn("use 7d, 24h or a date", out)

    def test_an_out_that_is_a_file_exits_2(self):
        """#2175: a clean refusal, not a traceback, like the command's other refusals."""
        self.cycle()
        self.out.write_text("not a directory")
        rc, out = self.run_cli("--since", SINCE, "--out", str(self.out))
        self.assertEqual(rc, 2)
        self.assertIn(f"cannot write to {self.out}: ", out)

    def test_an_out_that_is_a_file_exits_2_with_nothing_in_the_window(self):
        """#2204: the refusal does not wait for a PR to write; nothing is created."""
        self.out.write_text("not a directory")
        for out_dir in (self.out, self.out / "sub"):
            rc, out = self.run_cli("--since", "1d", "--out", str(out_dir))
            self.assertEqual(rc, 2, out)
            self.assertIn(f"cannot write to {out_dir}: Not a directory", out)
        self.assertEqual(self.out.read_text(), "not a directory")

    def test_an_out_that_is_a_file_reads_the_same_with_or_without_a_pr(self):
        """#2251: both windows refuse a file-named --out with the same words."""
        self.out.write_text("not a directory")
        messages = []
        for since in ("1d", SINCE):
            if since == SINCE:
                self.cycle()
            rc, out = self.run_cli("--since", since, "--out", str(self.out))
            self.assertEqual(rc, 2, out)
            messages.append(out.split(f"cannot write to {self.out}: ")[1].splitlines()[0])
        self.assertEqual(messages, ["Not a directory"] * 2)

    def test_a_link_to_nothing_reads_the_same_with_or_without_a_pr(self):
        """#2493: an --out that is a link to nothing, or under one, refuses in both windows; the
        empty window used to look past it to its parent and succeed."""
        self.cycle()
        self.out.mkdir()
        link = self.out / "link"
        link.symlink_to(self.out / "missing")
        for target in (link, link / "child"):
            messages = []
            for since in ("1d", SINCE):
                rc, out = self.run_cli("--since", since, "--out", str(target))
                self.assertEqual(rc, 2, out)
                messages.append(out.split(f"cannot write to {target}: ")[1].splitlines()[0])
            self.assertEqual(messages, ["Not a directory"] * 2, target)
            self.assertFalse((self.out / "missing").exists())

    def test_a_pr_skipped_as_not_merged_still_makes_the_directory(self):
        """#2494, as the docs now say: only a window with no PR turn leaves DIR uncreated."""
        self.other_pr(8, th.T + 700)
        rc, out = self.run_cli("--since", SINCE, "--out", str(self.out))
        self.assertEqual(rc, 0, out)
        self.assertIn("skipped #8: not merged (open)", out)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_an_unwritable_filesystem_refuses_with_nothing_in_the_window(self):
        """#2252: the empty window writes for real, so a read-only mount (which permission bits
        don't show) exits 2, with no directory made."""
        refuse = OSError(errno.EROFS, os.strerror(errno.EROFS))
        target = self.out / "a" / "b"
        with mock.patch.object(history_batch.tempfile, "TemporaryFile", side_effect=refuse):
            rc, out = self.run_cli("--since", "1d", "--out", str(target))
        self.assertEqual(rc, 2, out)
        self.assertIn(f"cannot write to {target}: Read-only file system", out)
        self.assertFalse(self.out.exists())

    def test_the_empty_window_makes_and_removes_no_directory(self):
        """#2489 review F1-F3: with nothing to write, the probe creates no directory and removes
        none, so it can never take one another process made or moved into place."""
        target = self.out / "a" / "b"
        self.out.mkdir()
        refuse = AssertionError("the empty window must not make or remove a directory")
        with mock.patch.object(Path, "mkdir", side_effect=refuse), \
                mock.patch.object(Path, "rmdir", side_effect=refuse), \
                mock.patch.object(os, "rmdir", side_effect=refuse):
            rc, out = self.run_cli("--since", "1d", "--out", str(target))
        self.assertEqual(rc, 0, out)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_an_unwritable_parent_refuses_with_nothing_in_the_window(self):
        """#2489 review F2: the refusal for the nearest existing directory, and nothing made."""
        target = self.out / "a" / "b"
        self.out.mkdir()
        refuse = PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        with mock.patch.object(history_batch.tempfile, "TemporaryFile", side_effect=refuse):
            rc, out = self.run_cli("--since", "1d", "--out", str(target))
        self.assertEqual(rc, 2, out)
        self.assertIn(f"cannot write to {target}: Permission denied", out)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_write_that_fails_midway_says_the_export_is_partial(self):
        """#2200: the files before the failure are kept and listed, and the exit is 2."""
        self.cycle()
        self.other_pr(8, th.T + 700)
        (self.out / "pr-8.md").mkdir(parents=True)          # pr-7 writes, pr-8 cannot
        rc, out = self.run_cli("--since", SINCE, "--out", str(self.out), "--format", "markdown",
                               "--offline")
        self.assertEqual(rc, 2)
        self.assertIn("wrote pr-7.md (#7)\ncould not write pr-8.md (#8): ", out)
        self.assertIn("stopped there, so this export is partial (the files above were kept)", out)
        self.assertIn("1 cycle(s) written", out)
        self.assertIn("written whether it merged or not (up to the failure above)", out)  # #2229
        self.assertTrue((self.out / "pr-7.md").is_file())
        (self.out / "pr-7.md").unlink()
        (self.out / "pr-7.md").mkdir()                       # #2213: the first write fails
        rc, out = self.run_cli("--since", SINCE, "--out", str(self.out), "--format", "markdown",
                               "--offline")
        self.assertEqual(rc, 2)
        self.assertIn("could not write pr-7.md (#7): ", out)
        self.assertIn("this export is partial (none was written before it)", out)
        self.assertIn("0 cycle(s) written", out)
        self.assertNotIn("nothing written", out)

    def export_past_the_size_limit(self, fmt):
        """Export PRs 7, 8 and 9 with 8's file larger than the process may write, so the kernel
        takes a part of it and then refuses the rest, as a disk that fills up does."""
        limit, real = 1 << 20, history_batch.render
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)

        def render(data, fmt):
            return "x" * (2 * limit) if data["pr"] == 8 else real(data, fmt)

        with mock.patch.object(history_batch, "render", render):
            resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))
            try:
                return self.run_cli("--since", SINCE, "--out", str(self.out), "--format", fmt,
                                    "--offline")
            finally:
                resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))

    def test_a_failed_write_keeps_the_last_good_export(self):
        """#3238: a write that fails partway leaves the previous file's bytes and mode, or no
        file where there was none, and no temp file; the entries after it are not written."""
        self.cycle()
        self.other_pr(8, th.T + 700)
        self.other_pr(9, th.T + 900)
        self.out.mkdir()
        for fmt, suffix in (("json", "json"), ("markdown", "md"), ("text", "txt")):
            for seeded in (True, False):
                with self.subTest(fmt=fmt, seeded=seeded):
                    for path in self.out.iterdir():
                        path.unlink()
                    bad, after = (self.out / f"pr-{n}.{suffix}" for n in (8, 9))
                    if seeded:
                        bad.write_bytes(b"last good 8")
                        bad.chmod(0o640)
                        after.write_bytes(b"last good 9")
                    rc, out = self.export_past_the_size_limit(fmt)
                    self.assertEqual(rc, 2, out)
                    self.assertIn(f"could not write {bad.name} (#8): {os.strerror(errno.EFBIG)}",
                                  out)
                    self.assertIn("(the files above were kept)", out)
                    self.assertNotIn("#9", out)
                    first = self.out / f"pr-7.{suffix}"
                    self.assertEqual(first.read_text(),
                                     th.History.run_cli(self, "--format", fmt, "--offline")[1])
                    self.assertEqual(sorted(self.out.iterdir()),
                                     [first, bad, after] if seeded else [first])
                    if seeded:
                        self.assertEqual((bad.read_bytes(), after.read_bytes()),
                                         (b"last good 8", b"last good 9"))
                        self.assertEqual(stat.S_IMODE(bad.stat().st_mode), 0o640)

    def test_a_new_file_follows_the_umask_and_a_replaced_one_keeps_its_mode(self):
        """#3238: publishing whole does not make an export private, nor wider than it was."""
        self.cycle()
        self.addCleanup(os.umask, os.umask(0o022))
        path = self.out / "pr-7.json"
        for umask, before, mode in ((0o022, None, 0o644), (0o077, None, 0o600),
                                    (0o022, 0o600, 0o600), (0o077, 0o664, 0o664)):
            with self.subTest(umask=oct(umask), before=before):
                path.unlink(missing_ok=True)
                os.umask(umask)
                if before is not None:
                    path.write_text("old")
                    path.chmod(before)
                rc, out = self.run_cli("--since", SINCE, "--out", str(self.out), "--format", "json")
                self.assertEqual(rc, 0, out)
                self.assertEqual(json.loads(path.read_text())["pr"], 7)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
                self.assertEqual(os.umask(umask), umask)            # read, not changed
                self.assertEqual(list(self.out.iterdir()), [path])

    def set_acl(self, path, kind, user, named, group, mask, other):
        """Set a POSIX ACL on ``path``, ``named`` being the access of a user it names: us, as a
        user namespace may map no other."""
        none = 0xFFFFFFFF
        rows = ((1, user, none), (2, named, os.getuid()), (4, group, none),
                (16, mask, none), (32, other, none))
        value = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *row) for row in rows)
        try:
            os.setxattr(path, f"system.posix_acl_{kind}", value)
        except OSError as exc:
            if exc.errno != errno.ENOTSUP:
                raise
            self.skipTest("no POSIX ACLs on this filesystem")

    def access(self, path):
        """``path``'s permission bits and its ACL, None when it has none."""
        try:
            acl = os.getxattr(path, "system.posix_acl_access")
        except OSError as exc:
            self.assertEqual(exc.errno, errno.ENODATA)
            acl = None
        return oct(stat.S_IMODE(path.stat().st_mode)), acl

    def export_watching_the_temp(self):
        """Export PR 7; return its access as the first data is written and once published."""
        seen, real = [], util.write_all

        def write_all(fd, data, *failure):
            link = Path(f"/proc/self/fd/{fd}")
            if os.readlink(link).startswith(f"{self.out.resolve()}/"):
                seen.append(self.access(link))
            return real(fd, data, *failure)

        with mock.patch.object(util, "write_all", write_all):
            rc, out = self.run_cli("--since", SINCE, "--out", str(self.out), "--format", "json")
        self.assertEqual(rc, 0, out)
        path = self.out / "pr-7.json"
        self.assertEqual(json.loads(path.read_text())["pr"], 7)
        self.assertEqual(list(self.out.iterdir()), [path])
        self.assertEqual(len(seen), 1)
        return seen[0], self.access(path)

    @unittest.skipUnless(sys.platform == "linux", "POSIX ACLs are read as Linux xattrs")
    def test_a_new_file_gets_the_directorys_default_acl_and_no_more(self):
        """#3902 review, F1: the default ACL, not the umask, says who may read a new file."""
        self.cycle()
        self.addCleanup(os.umask, os.umask(0o022))
        self.out.mkdir()
        for acl in ((7, 4, 0, 0, 0), (7, 4, 0, 4, 0), (7, 6, 5, 7, 4)):
            with self.subTest(acl=acl):
                self.set_acl(self.out, "default", *acl)
                (self.out / "pr-7.json").unlink(missing_ok=True)
                plain = self.out / "plain"
                plain.write_text("as open makes it")
                expected = self.access(plain)
                plain.unlink()
                self.assertEqual(self.export_watching_the_temp(), (expected, expected))

    @unittest.skipUnless(sys.platform == "linux", "POSIX ACLs are read as Linux xattrs")
    def test_a_replaced_file_keeps_its_acl_and_takes_none_from_the_directory(self):
        """#3902 review: neither the owning group nor a user the directory names gains access."""
        self.cycle()
        self.out.mkdir()
        path = self.out / "pr-7.json"
        for own in (None, (6, 4, 0, 4, 0)):
            with self.subTest(own=own):
                self.set_acl(self.out, "default", 7, 7, 7, 7, 4)
                path.unlink(missing_ok=True)
                old = self.root / "old"             # made outside DIR, so with no ACL of its own
                old.write_text("old")
                old.chmod(0o640)
                if own:
                    self.set_acl(old, "access", *own)
                old.rename(path)
                expected = self.access(path)
                self.assertEqual(expected[1] is None, own is None)
                self.assertEqual(self.export_watching_the_temp(), (expected, expected))

    def test_a_replaced_file_keeps_its_special_bits_as_a_direct_write_does(self):
        """#3902 review, F2: the sticky bit stays; a set-ID bit goes where a write clears it."""
        self.cycle()
        self.out.mkdir()
        path, plain = self.out / "pr-7.json", self.root / "plain"
        for before in (0o1640, 0o2640, 0o4640, 0o6755, 0o7777):
            with self.subTest(before=oct(before)):
                for each in (path, plain):
                    each.write_text("old")
                    each.chmod(before)
                plain.write_text("new")
                rc, out = self.run_cli("--since", SINCE, "--out", str(self.out), "--format", "json")
                self.assertEqual(rc, 0, out)
                self.assertEqual(oct(stat.S_IMODE(path.stat().st_mode)),
                                 oct(stat.S_IMODE(plain.stat().st_mode)))

    def test_a_set_id_bit_is_dropped_when_the_file_changes_hands(self):
        """#3902 review, F2: kept, it would name the exporting user, not the old owner."""
        self.out.mkdir()
        path, temp, real = self.out / "pr-7.json", self.root / "temp", os.fstat
        path.write_text("old")
        path.chmod(0o7640)

        def fstat(fd):
            info = list(real(fd))
            info[stat.ST_UID] += 1
            info[stat.ST_GID] += 1
            return os.stat_result(info)

        with temp.open("w") as file, mock.patch.object(history_batch.os, "fstat", fstat):
            history_batch._permit(path, file.fileno())
        self.assertEqual(oct(stat.S_IMODE(temp.stat().st_mode)), oct(0o1640))

    def test_a_link_of_the_files_name_is_replaced_not_followed(self):
        """#3238: nothing outside DIR is written, and the target's mode is not taken."""
        self.cycle()
        self.addCleanup(os.umask, os.umask(0o022))
        self.out.mkdir()
        target, path = self.root / "elsewhere", self.out / "pr-7.txt"
        target.write_text("not an export")
        target.chmod(0o600)
        path.symlink_to(target)
        self.assertEqual(self.run_cli("--since", SINCE, "--out", str(self.out))[0], 0)
        self.assertFalse(path.is_symlink())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
        self.assertEqual(target.read_text(), "not an export")

    def test_a_failed_directory_sync_leaves_the_new_file_in_place(self):
        """#3238, as the docs say: after the rename the new export stands, whole, and the
        export still stops and reports it."""
        self.cycle()
        self.other_pr(8, th.T + 700)
        self.out.mkdir()
        path, real = self.out / "pr-7.txt", os.fsync
        path.write_text("old")

        def fsync(fd):
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real(fd)

        with mock.patch.object(util.os, "fsync", fsync):
            rc, out = self.run_cli("--since", SINCE, "--out", str(self.out), "--offline")
        self.assertEqual(rc, 2, out)
        self.assertIn(f"could not write pr-7.txt (#7): {os.strerror(errno.EIO)}", out)
        self.assertEqual(path.read_text(), th.History.run_cli(self, "--offline")[1])
        self.assertEqual(list(self.out.iterdir()), [path])


if __name__ == "__main__":
    unittest.main()
