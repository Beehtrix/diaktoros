"""A cleanup sweep that holds the pool delays a turn's start and end; it never fails them."""
import _home_guard  # noqa: F401
import contextlib
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from diaktoros import native_cleanup, native_recovery, native_storage, run_supervisor


class PoolWait(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.pool = native_cleanup.Manager(self.root / 'native-cleanup')
        self.enterContext(mock.patch.object(native_storage.Workspace, '_devices', return_value=[]))

    def turn(self):
        """A native turn's workspace, its processes proven gone and its result ready."""
        w = native_storage.Workspace(64, cleanup_manager=self.pool)
        receipt = self.pool.prepare(w)
        w.image.write_bytes(b'fixture image')
        w.image.chmod(0o600)
        w.mount.mkdir(mode=0o700)
        receipt.update('created', image_identity=native_recovery._identity(w.image.lstat()))
        for state in ('attached', 'armed', 'running', 'drained'):
            receipt.update(state)
        receipt.close()
        return w

    @contextlib.contextmanager
    def sweeping(self, seconds=0.5):
        """Another process's sweep, holding the pool while it waits for a busy image."""
        held = threading.Event()

        def sweep():
            with native_recovery.Record(self.pool.root, create=True):
                held.set()
                time.sleep(seconds)
        thread = threading.Thread(target=sweep)
        thread.start()
        self.assertTrue(held.wait(5))
        try:
            yield
        finally:
            thread.join()

    def test_a_turn_that_starts_during_a_sweep_starts(self):
        with self.sweeping():
            w = native_storage.Workspace(64, cleanup_manager=self.pool)
            self.pool.prepare(w).close()
        native_storage.os.close(w._disposal_lease)
        self.assertTrue(w.root.is_dir())

    def test_a_turn_that_ends_during_a_sweep_frees_its_storage(self):
        w = self.turn()
        with self.sweeping():
            w._cleanup()
        self.assertFalse(w.root.exists())

    def test_a_published_review_is_not_recorded_as_failed(self):
        sup = run_supervisor.Supervisor(self.root / 'runs.sqlite')
        sup.enqueue('delivery', 'owner/repo', 1, 'abc', 'reviewer')
        run_id = sup.get('delivery')['id']
        with sup._connect() as con:
            con.execute("UPDATE runs SET state='running', owner='owner', lease=?", (time.time() + 60,))
            con.execute("INSERT INTO review_receipts(run_id,state,generation,principal_id,created,"
                        "confirmed) VALUES(?,'confirmed','g',1,1,2)", (run_id,))
        w = self.turn()

        def turn(turn):
            w._cleanup()        # run_turn leaving its workspace, after the review was posted
            turn.rc = 0
        with self.sweeping(), mock.patch.object(sup, '_production_turn', side_effect=turn), \
                mock.patch.object(sup, '_production_finish') as finish:
            sup._run_production(run_id, 'owner')
        ended = finish.call_args.args[0]
        self.assertEqual(ended.error, None)
        self.assertEqual(sup.complete_uncertain(run_id, 'owner', ended.rc, ended.error,
                                                stopped=ended.stopped, retry=ended.retry), 'succeeded')

    def test_a_turn_waits_longer_than_a_sweep_may_take(self):
        # A sweep worker whose parent died holds the pool until its own alarm, a little later.
        [alarm] = re.findall(r'float\(sys\.argv\[4\]\) \+ (\d+)', native_cleanup._SWEEP_WORKER_CODE)
        self.assertGreater(native_recovery.POOL_WAIT_SECONDS, native_cleanup.SWEEP_SECONDS + int(alarm))

    def test_a_lease_held_past_the_wait_still_refuses(self):
        with self.sweeping(1), self.assertRaises(BlockingIOError):
            native_recovery.Record(self.pool.root, wait=0.2)


if __name__ == '__main__':
    unittest.main()
