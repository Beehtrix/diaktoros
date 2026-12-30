"""The native storage sweep in a gate says nothing on stdout and leaves the gate its time."""
import _home_guard  # noqa: F401
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from diaktoros import gh, native_cleanup, native_storage, run_supervisor

SOURCE = str(Path(native_cleanup.__file__).resolve().parent.parent)
# What a gate does with its supervisor (``gate.enqueue_isolated``), then its answer. With a last
# argument, the watchdog's ledger sweep (``watchdog.sweep_ledger``): the same without a runtime.
GATE = '''
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from unittest import mock
from diaktoros.run_supervisor import Supervisor
root = Path(sys.argv[2])
runtime = {} if sys.argv[3:] else {'production_config': root / 'runtime.json',
                                   'hermes_home': root / 'home'}
with mock.patch.object(sys, 'platform', 'darwin'):
    Supervisor(root / 'runs.sqlite', **runtime).recover()
print('[SILENT]')
'''


class GateSweep(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / 'home').mkdir()
        (self.root / 'runtime.json').write_text('{}')
        (self.root / 'runtime.json').chmod(0o600)
        self.pool = native_cleanup.Manager(self.root / 'native-cleanup')

    def full_disk(self):
        return mock.patch.object(native_cleanup.shutil, 'disk_usage',
                                 return_value=SimpleNamespace(free=1))

    def refuse_a_turn(self):
        """A turn that met a full disk leaves the pool paused, and its notice waiting."""
        with self.full_disk(), self.assertRaises(native_cleanup.AdmissionRefused):
            self.pool.prepare(native_storage.Workspace(64, cleanup_manager=self.pool))

    def script(self, *watchdog):
        done = subprocess.run([sys.executable, '-c', GATE, SOURCE, str(self.root), *watchdog],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_a_waiting_storage_notice_is_not_a_gates_answer(self):
        # Hermes drops the event only for the exact answer [SILENT]; any other text starts the
        # route's agent, in the gateway, outside the sandbox.
        self.refuse_a_turn()
        self.assertEqual(self.script(), '[SILENT]\n')
        # The watchdog's sweep, whose stdout is the operator's console, still delivers it.
        self.assertEqual({n['state'] for n in self.pool.status()['notices']}, {'pending'})
        self.assertIn('native turns paused', self.script('watchdog'))
        self.assertEqual(self.pool.status()['notices'], [])

    def test_changes_only_gates_saw_never_stop_a_healthy_pool(self):
        # Each full disk and recovery is a notice, and only the watchdog's sweep takes them out.
        self.refuse_a_turn()
        with self.full_disk():
            self.pool.sweep(notify=lambda message: None)         # delivered, still paused
        for _ in range(4):                                       # eight more, ending on a pause
            self.assertEqual(self.script(), '[SILENT]\n')       # the disk is free again
            self.refuse_a_turn()
        self.assertIn('native turns resumed', self.script('watchdog'))
        w = native_storage.Workspace(64, cleanup_manager=self.pool)
        self.pool.prepare(w).close()                            # the next turn is admitted
        os.close(w._disposal_lease)

    def test_a_full_store_keeps_the_notices_whose_delivery_failed(self):
        # They may have reached someone, so they stay on record; one nobody was sent does not.
        def refused(message):
            raise RuntimeError('observer down')
        for _ in range(3):
            self.refuse_a_turn()
            self.pool.sweep()                                    # recovered: a second notice
            self.pool.sweep(notify=refused)                      # both are tried, both fail
        failed = [n['id'] for n in self.pool.status()['notices']]
        self.refuse_a_turn()
        self.pool.sweep()                                        # eight held
        self.refuse_a_turn()
        kept = self.pool.status()['notices']
        self.assertEqual([n['id'] for n in kept if n['state'] == 'uncertain'], failed)
        self.assertEqual([n['state'] for n in kept], ['uncertain'] * 6 + ['pending'])

    def test_a_stuck_sweep_does_not_spend_a_gates_time(self):
        supervisor = run_supervisor.Supervisor(
            self.root / 'runs.sqlite', production_config=self.root / 'runtime.json',
            hermes_home=self.root / 'home')

        def overrun(*_):
            raise gh.GateBudgetExceeded('the gate ran out of time inside the storage sweep')
        self.addCleanup(signal.signal, signal.SIGALRM, signal.signal(signal.SIGALRM, overrun))
        self.addCleanup(signal.setitimer, signal.ITIMER_REAL, 0)
        with mock.patch.object(run_supervisor.sys, 'platform', 'darwin'), \
                mock.patch.object(native_cleanup, '_SWEEP_WORKER_CODE', 'import time; time.sleep(30)'):
            signal.setitimer(signal.ITIMER_REAL, 10)         # half of a gate's 20 seconds
            supervisor.recover()
            signal.setitimer(signal.ITIMER_REAL, 0)
        self.assertEqual(supervisor.native_cleanup_results['status'], 'timeout')

    def test_a_gate_sweeps_both_pools_and_the_ledger_sweep_keeps_its_full_time(self):
        # Pending images older than five minutes pause every turn, so the event that brings the
        # next turn must still clear one that macOS has let go.
        proofs = native_cleanup.Manager(self.root / 'native-proof-cleanup')
        ledger = self.root / 'runs.sqlite'
        with mock.patch.object(run_supervisor.sys, 'platform', 'darwin'), \
                mock.patch.object(native_cleanup, 'bounded_sweep', return_value={}) as sweep:
            run_supervisor.Supervisor(ledger, production_config=self.root / 'runtime.json',
                                      hermes_home=self.root / 'home').recover()
            run_supervisor.Supervisor(ledger).recover()      # as the watchdog sweeps the ledger
        self.assertEqual(sweep.call_args_list, [
            mock.call(self.pool.root, seconds=4, deliver=False),
            mock.call(proofs.root, seconds=4, deliver=False),
            mock.call(self.pool.root), mock.call(proofs.root)])


if __name__ == '__main__':
    unittest.main()
