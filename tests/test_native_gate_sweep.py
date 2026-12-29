"""The native storage sweep in a gate says nothing on stdout and leaves the gate its time."""
import _home_guard  # noqa: F401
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
# What a gate does with its supervisor (``gate.enqueue_isolated``), then its answer.
GATE = '''
import sys
sys.path.insert(0, sys.argv[1])
from pathlib import Path
from unittest import mock
from diaktoros.run_supervisor import Supervisor
root = Path(sys.argv[2])
with mock.patch.object(sys, 'platform', 'darwin'):
    Supervisor(root / 'runs.sqlite', production_config=root / 'runtime.json',
               hermes_home=root / 'home').recover()
print('[SILENT]')
'''


class GateSweep(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.root / 'home').mkdir()
        (self.root / 'runtime.json').write_text('{}')
        (self.root / 'runtime.json').chmod(0o600)
        self.pool = native_cleanup.Manager(self.root / 'native-cleanup')

    def refuse_a_turn(self):
        """A turn that met a full disk leaves the pool paused, and its notice waiting."""
        with mock.patch.object(native_cleanup.shutil, 'disk_usage',
                               return_value=SimpleNamespace(free=1)):
            with self.assertRaises(native_cleanup.AdmissionRefused):
                self.pool.prepare(native_storage.Workspace(64, cleanup_manager=self.pool))

    def test_a_waiting_storage_notice_is_not_a_gates_answer(self):
        # Hermes drops the event only for the exact answer [SILENT]; any other text starts the
        # route's agent, in the gateway, outside the sandbox.
        self.refuse_a_turn()
        gate = subprocess.run([sys.executable, '-c', GATE, SOURCE, str(self.root)],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((gate.returncode, gate.stdout), (0, '[SILENT]\n'), gate.stderr)
        # The watchdog's sweep, whose stdout is the operator's console, still delivers it.
        self.assertEqual({n['state'] for n in self.pool.status()['notices']}, {'pending'})
        said = []
        self.pool.sweep(notify=said.append)
        self.assertIn('native turns paused', said[0])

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
