"""A live turn whose host slept past its lease keeps its run, and can still post its review."""
import _home_guard  # noqa: F401
import tempfile
import time
import unittest
from pathlib import Path

from diaktoros import review_receipt, run_supervisor


class OneBeat:
    """The heartbeat's stop event: one beat, then the end."""
    def __init__(self):
        self.beats = 0

    def wait(self, _seconds):
        self.beats += 1
        return self.beats > 1


class LeaseAfterSleep(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.sup = run_supervisor.Supervisor(self.root / 'runs.sqlite')
        self.sup.enqueue('delivery', 'owner/repo', 1, 'a' * 40, 'reviewer')
        self.run_id = self.sup.get('delivery')['id']
        # The last beat before the host slept for two minutes: the lease is wall-clock time, and
        # the heartbeat's wait (monotonic) did not run meanwhile.
        self.update(state='running', owner='owner', pid=12345, generation='g',
                    launch_intent=time.time() - 600, lease=time.time() - 60)

    def update(self, **values):
        with self.sup._connect() as con:
            con.execute('UPDATE runs SET ' + ','.join(k + '=?' for k in values) + ' WHERE id=?',
                        (*values.values(), self.run_id))

    def test_the_first_beat_after_a_sleep_renews_the_lease(self):
        self.sup._heartbeat(self.run_id, 'owner', OneBeat())
        self.assertGreater(self.sup.get('delivery')['lease'], time.time())
        self.sup.recover()                       # the next event's or sweep's
        self.assertEqual(self.sup.get('delivery')['state'], 'running')
        review_receipt.ReceiptLedger(self.sup.db, self.run_id, 'g').claim(7, 'APPROVE')

    def test_a_quarantined_or_foreign_run_is_never_revived(self):
        for state, owner in (('uncertain', 'owner'), ('failed', 'owner'), ('running', 'another worker')):
            with self.subTest(state=state, owner=owner):
                before = time.time() - 60
                self.update(state=state, owner=owner, lease=before)
                self.sup._heartbeat(self.run_id, 'owner', OneBeat())
                self.assertEqual(self.sup.get('delivery')['lease'], before)


if __name__ == '__main__':
    unittest.main()
