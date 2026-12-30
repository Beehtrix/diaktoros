"""A turn interrupted while its image is prepared must not stop native turns for good."""
import _home_guard  # noqa: F401
import errno
import os
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from diaktoros import native_cleanup, native_recovery, native_storage

SOURCE = str(Path(native_recovery.__file__).resolve().parent.parent)
OLD, NEW = str(uuid.uuid4()), str(uuid.uuid4())
# A worker that dies while `hdiutil create` runs: registered, with whatever creation left.
DYING_WORKER = '''
import os, sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from unittest import mock
from diaktoros import native_cleanup, native_recovery, native_storage
pool = native_cleanup.Manager(Path(sys.argv[2]))
w = native_storage.Workspace(64, cleanup_manager=pool)
with mock.patch.object(native_recovery, 'boot_identity', return_value=sys.argv[3]):
    pool.prepare(w)
if sys.argv[4] != 'registered':
    w.mount.mkdir(mode=0o700)
if sys.argv[4] == 'partial-image':
    w.image.write_bytes(b'partial')
    w.image.chmod(0o644)
os.kill(os.getpid(), 9)
'''


class InterruptedPreparation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def pool(self, name='native-cleanup'):
        return native_cleanup.Manager(self.root / name)

    def sweep(self, pool, *, boot, devices=()):
        with mock.patch.object(native_recovery, 'boot_identity', return_value=boot), \
                mock.patch.object(native_storage.Workspace, '_devices', return_value=list(devices)):
            return pool.sweep()['summary']

    def next_turn(self, pool):
        w = native_storage.Workspace(64, cleanup_manager=pool)
        with mock.patch.object(native_recovery, 'boot_identity', return_value=NEW):
            pool.prepare(w).close()
        os.close(w._disposal_lease)

    def test_a_reboot_ends_a_preparation_that_died_while_its_image_was_created(self):
        for left in ('registered', 'mount', 'partial-image'):
            with self.subTest(left=left):
                pool = self.pool(left)
                subprocess.run([sys.executable, '-c', DYING_WORKER, SOURCE, str(pool.root), OLD, left],
                               timeout=30)
                self.assertEqual(len(list(pool.volumes.iterdir())), 1)
                self.assertTrue(self.sweep(pool, boot=OLD)['paused'])      # the same boot: no proof
                self.assertTrue(self.sweep(pool, boot=NEW, devices=['/dev/disk9'])['paused'])
                summary = self.sweep(pool, boot=NEW)
                self.assertFalse(summary['paused'], summary['reason'])
                self.assertEqual(list(pool.volumes.iterdir()), [])
                self.next_turn(pool)

    def test_a_workspace_still_mounted_after_a_reboot_is_kept(self):
        real = Path.stat

        def mounted(path, **options):
            info = real(path, **options)            # mode, inode, device, ...
            return os.stat_result((*info[:2], info.st_dev + 1, *info[3:])) if path.name == 'mount' else info
        for left in ('registered', 'created'):
            with self.subTest(left=left):
                pool = self.pool(left)
                w = native_storage.Workspace(64, cleanup_manager=pool)
                with mock.patch.object(native_recovery, 'boot_identity', return_value=OLD):
                    receipt = pool.prepare(w)
                w.mount.mkdir(mode=0o700)
                (w.mount / 'work').write_text('kept')
                if left == 'created':
                    w.image.write_bytes(b'fixture image')
                    w.image.chmod(0o600)
                    receipt.update('created', image_identity=native_recovery._identity(w.image.lstat()))
                receipt.close()
                os.close(w._disposal_lease)
                with mock.patch.object(Path, 'stat', mounted):
                    self.assertTrue(self.sweep(pool, boot=NEW)['paused'])
                self.assertEqual((w.mount / 'work').read_text(), 'kept')

    def test_a_failed_registration_is_the_error_the_turn_reports(self):
        # Another error in its place would also decide whether the run is tried again.
        full = OSError(errno.ENOSPC, 'No space left on device')
        with mock.patch.object(native_storage.sys, 'platform', 'darwin'), \
                mock.patch.object(native_storage.Path, 'is_file', return_value=True), \
                mock.patch.object(native_recovery, 'register', side_effect=full), \
                self.assertRaises(OSError) as raised:
            native_storage.Workspace(64, cleanup_manager=self.pool()).__enter__()
        self.assertIs(raised.exception, full)

    def test_a_registration_that_fails_leaves_nothing_behind(self):
        real = os.open

        def full_disk(path, *args, **kwargs):
            if str(path).endswith('disposal.lock'):
                raise OSError(errno.ENOSPC, 'No space left on device')
            return real(path, *args, **kwargs)
        no_boot = native_recovery.RecoveryError('kernel boot identity unavailable')
        for failure, said in ((mock.patch.object(native_recovery, 'boot_identity', side_effect=no_boot),
                               'boot identity'),
                              (mock.patch.object(native_cleanup.os, 'open', full_disk), 'No space left')):
            with self.subTest(said):
                pool = self.pool(said.replace(' ', '-'))
                with failure, self.assertRaisesRegex((native_recovery.RecoveryError, OSError), said):
                    pool.prepare(native_storage.Workspace(64, cleanup_manager=pool))
                self.assertEqual(list(pool.volumes.iterdir()), [])
                self.next_turn(pool)


if __name__ == '__main__':
    unittest.main()
