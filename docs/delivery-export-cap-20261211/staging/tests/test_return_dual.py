import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from sdd_data.return_dual import ReturnJournal, DualPending, publish_return


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.j = ReturnJournal(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(lambda: self.j.close())
        self.calls = []
        self.receipt = None
        def rpc(name, **p):
            self.calls.append((name, p))
            if name == 'return_dual_status':
                return self.receipt
            if name == 'publish_central_returns':
                self.receipt = {'state': 'pending', 'source_committed': True, 'cloudflare_committed': False}
                raise ConnectionError('lost response after source commit')
        self.boundary = SimpleNamespace(job='fixture', worker='fixture-worker', control=SimpleNamespace(rpc=rpc), begin=lambda: None)
        self.prepared = 0

    def prepare(self):
        self.prepared += 1
        return [{'shipment_id': 'fixture'}], {'source_complete': True}

    def test_crash_restart_lost_source_response_retains_original_intent(self):
        with self.assertRaises(DualPending):
            publish_return(self.boundary, self.j, 123, self.prepare)
        original = self.j.get('fixture')
        self.j.close()
        self.j = ReturnJournal(self.temp.name)
        with self.assertRaises(DualPending):
            publish_return(self.boundary, self.j, 123, self.prepare)
        self.assertEqual(self.j.get('fixture'), original)
        self.assertEqual(self.prepared, 1)
        self.assertEqual(sum(n == 'publish_central_returns' for n, _ in self.calls), 1)

    def test_only_two_receipts_can_succeed_after_target_recovery(self):
        self.receipt = {'state': 'pending', 'source_committed': True, 'cloudflare_committed': False}
        with self.assertRaises(DualPending):
            publish_return(self.boundary, self.j, 123, self.prepare)
        self.receipt = {'state': 'complete', 'source_committed': True, 'cloudflare_committed': True}
        self.assertEqual(publish_return(self.boundary, self.j, 123, self.prepare), self.receipt)
        self.assertEqual(self.prepared, 0)

    def test_uuid_payload_immutable(self):
        self.j.save('fixture', [], 123)
        with self.assertRaises(ValueError):
            self.j.save('fixture', [{'different': 1}], 123)

    def test_complete_payload_retention_keeps_receipts_and_pending_input(self):
        self.j.save('pending', [{'shipment_id': 'pending-fixture'}], 123)
        for n in range(26):
            self.j.save(str(n), [{'shipment_id': str(n)}], 123)
            self.j.receipt(str(n), {'state': 'complete', 'source_committed': True, 'cloudflare_committed': True})
        self.assertTrue(self.j.get('0')['compacted'])
        self.assertEqual(self.j.get('25')['rows'], [{'shipment_id': '25'}])
        self.assertEqual(self.j.get('pending')['rows'], [{'shipment_id': 'pending-fixture'}])
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM intents WHERE state='complete' AND receipt IS NOT NULL").fetchone()[0], 26)

    def test_source_down_preserves_intent(self):
        self.j.save('fixture', [{'driver_id': 'fixture'}], 123)
        self.boundary.control.rpc = lambda *a, **p: (_ for _ in ()).throw(ConnectionError())
        with self.assertRaises(DualPending):
            publish_return(self.boundary, self.j, 123, self.prepare)
        self.assertIsNotNone(self.j.get('fixture'))
        self.assertEqual(self.prepared, 0)

    def test_confirmed_validation_failure_is_durable_failed_not_endless_retry(self):
        from sdd_data.retry import ControlError
        self.j.save('fixture', [], 123)
        def rpc(name, **p):
            if name == 'return_dual_status':
                return None
            raise ControlError(name, 400, 'P0001')
        self.boundary.control.rpc = rpc
        with self.assertRaises(ControlError):
            publish_return(self.boundary, self.j, 123, self.prepare)
        self.assertEqual(self.j.db.execute('SELECT state FROM intents').fetchone()[0], 'failed')
        self.assertIsNotNone(self.j.get('fixture'))
