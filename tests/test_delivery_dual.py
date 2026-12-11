import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from sdd_data.delivery_dual import DeliveryJournal, DualPending, publish_delivery


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.j = DeliveryJournal(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(lambda: self.j.close())
        self.calls = []
        self.receipt = None
        def rpc(name, **p):
            self.calls.append((name, p))
            if name == 'delivery_dual_status':
                return self.receipt
            if name == 'publish_central_delivery_realtime':
                self.receipt = {'state': 'pending', 'source_committed': True, 'cloudflare_committed': False}
                raise ConnectionError('lost response after source commit')
        self.boundary = SimpleNamespace(job='fixture', worker='fixture-worker', control=SimpleNamespace(rpc=rpc), begin=lambda: None)
        self.prepared = 0

    def prepare(self):
        self.prepared += 1
        return [{'driver_id': 'fixture'}], datetime.now(timezone.utc)

    def test_crash_restart_lost_source_response_retains_original_intent(self):
        with self.assertRaises(DualPending):
            publish_delivery(self.boundary, self.j, self.prepare)
        original = self.j.get('fixture')
        self.j.close()
        self.j = DeliveryJournal(self.temp.name)
        with self.assertRaises(DualPending):
            publish_delivery(self.boundary, self.j, self.prepare)
        self.assertEqual(self.j.get('fixture'), original)
        self.assertEqual(self.prepared, 1)
        self.assertEqual(sum(n == 'publish_central_delivery_realtime' for n, _ in self.calls), 1)

    def test_only_two_receipts_can_succeed_after_target_recovery(self):
        self.receipt = {'state': 'pending', 'source_committed': True, 'cloudflare_committed': False}
        with self.assertRaises(DualPending):
            publish_delivery(self.boundary, self.j, self.prepare)
        self.receipt = {'state': 'complete', 'source_committed': True, 'cloudflare_committed': True}
        self.assertEqual(publish_delivery(self.boundary, self.j, self.prepare), self.receipt)
        self.assertEqual(self.prepared, 0)

    def test_uuid_payload_immutable(self):
        self.j.save('fixture', [], 'stamp')
        with self.assertRaises(ValueError):
            self.j.save('fixture', [{'different': 1}], 'stamp')

    def test_source_down_preserves_intent(self):
        self.j.save('fixture', [{'driver_id': 'fixture'}], 'stamp')
        self.boundary.control.rpc = lambda *a, **p: (_ for _ in ()).throw(ConnectionError())
        with self.assertRaises(DualPending):
            publish_delivery(self.boundary, self.j, self.prepare)
        self.assertIsNotNone(self.j.get('fixture'))
        self.assertEqual(self.prepared, 0)

    def test_confirmed_validation_failure_is_durable_failed_not_endless_retry(self):
        from sdd_data.retry import ControlError
        self.j.save('fixture', [], 'old-stamp')
        def rpc(name, **p):
            if name == 'delivery_dual_status':
                return None
            raise ControlError(name, 400, 'P0001')
        self.boundary.control.rpc = rpc
        with self.assertRaises(ControlError):
            publish_delivery(self.boundary, self.j, self.prepare)
        self.assertEqual(self.j.db.execute('SELECT state FROM intents').fetchone()[0], 'failed')
        self.assertIsNotNone(self.j.get('fixture'))
