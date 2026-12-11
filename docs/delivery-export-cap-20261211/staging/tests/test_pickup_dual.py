import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sdd_data.pickup_dual import PickupJournal, DualPending, publish_pickup
from sdd_data import source_job


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.j = PickupJournal(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(lambda: self.j.close())
        self.calls = []
        self.receipt = None

        def rpc(name, **p):
            self.calls.append((name, p))
            if name == 'pickup_dual_status':
                return self.receipt
            if name == 'publish_central_pickup':
                self.receipt = {'state': 'pending', 'source_committed': True, 'cloudflare_committed': False}
                raise ConnectionError('lost response after source commit')

        self.boundary = SimpleNamespace(
            job='fixture',
            worker='fixture-worker',
            control=SimpleNamespace(rpc=rpc, url='https://example.invalid/rest/v1/'),
            begin=lambda: None,
        )
        self.prepared = 0

    def prepare(self):
        self.prepared += 1
        return [{'tracking_id': 'fixture'}], {'source_complete': True}

    def test_crash_restart_lost_source_response_retains_original_intent(self):
        with self.assertRaises(DualPending):
            publish_pickup(self.boundary, self.j, ('KV1',), self.prepare)
        original = self.j.get('fixture')
        self.j.close()
        self.j = PickupJournal(self.temp.name)
        with self.assertRaises(DualPending):
            publish_pickup(self.boundary, self.j, ('KV1',), self.prepare)
        self.assertEqual(self.j.get('fixture'), original)
        self.assertEqual(self.prepared, 1)
        self.assertEqual(sum(n == 'publish_central_pickup' for n, _ in self.calls), 1)

    def test_only_two_receipts_can_succeed_after_target_recovery(self):
        self.receipt = {'state': 'pending', 'source_committed': True, 'cloudflare_committed': False}
        with self.assertRaises(DualPending):
            publish_pickup(self.boundary, self.j, ('KV1',), self.prepare)
        self.receipt = {'state': 'complete', 'source_committed': True, 'cloudflare_committed': True}
        self.assertEqual(publish_pickup(self.boundary, self.j, ('KV1',), self.prepare), self.receipt)
        self.assertEqual(self.prepared, 0)

    def test_successful_source_response_still_waits_for_cloudflare(self):
        def rpc(name, **payload):
            self.calls.append((name, payload))
            if name == 'pickup_dual_status':
                return self.receipt
            self.receipt = {'state': 'pending', 'source_committed': True, 'cloudflare_committed': False}
            return 1

        self.boundary.control.rpc = rpc
        with self.assertRaises(DualPending):
            publish_pickup(self.boundary, self.j, ('KV1',), self.prepare)
        self.assertEqual(self.j.db.execute('SELECT state FROM intents').fetchone()[0], 'pending')
        self.receipt = {'state': 'complete', 'source_committed': True, 'cloudflare_committed': True}
        publish_pickup(self.boundary, self.j, ('KV1',), self.prepare)
        self.assertEqual(self.prepared, 1)
        self.assertEqual(sum(name == 'publish_central_pickup' for name, _ in self.calls), 1)

    def test_uuid_payload_immutable(self):
        self.j.save('fixture', {'rows': [], 'snapshot': 'fixture', 'at': '2026-12-10T00:00:00+07:00', 'areas': ['KV1'], 'complete': True})
        with self.assertRaises(ValueError):
            self.j.save('fixture', {'rows': [{'different': 1}], 'snapshot': 'fixture', 'at': '2026-12-10T00:00:00+07:00', 'areas': ['KV1'], 'complete': True})

    def test_complete_payload_retention_keeps_receipts_and_pending_input(self):
        self.j.save('pending', {'rows': [{'tracking_id': 'pending-fixture'}]})
        for n in range(4):
            self.j.save(str(n), {'rows': [{'tracking_id': str(n)}]})
            self.j.receipt(str(n), {'state': 'complete', 'source_committed': True, 'cloudflare_committed': True})
        self.assertTrue(self.j.get('0')['compacted'])
        self.assertTrue(self.j.get('1')['compacted'])
        self.assertEqual(self.j.get('3')['rows'], [{'tracking_id': '3'}])
        self.assertEqual(self.j.get('pending')['rows'], [{'tracking_id': 'pending-fixture'}])
        self.assertEqual(self.j.db.execute("SELECT count(*) FROM intents WHERE state='complete' AND receipt IS NOT NULL").fetchone()[0], 4)

    def test_source_down_preserves_intent(self):
        self.j.save('fixture', {'rows': [{'tracking_id': 'fixture'}]})
        self.boundary.control.rpc = lambda *a, **p: (_ for _ in ()).throw(ConnectionError())
        with self.assertRaises(DualPending):
            publish_pickup(self.boundary, self.j, ('KV1',), self.prepare)
        self.assertIsNotNone(self.j.get('fixture'))
        self.assertEqual(self.prepared, 0)

    def test_confirmed_validation_failure_is_durable_failed_not_endless_retry(self):
        from sdd_data.retry import ControlError
        self.j.save('fixture', {'rows': [], 'snapshot': 'fixture', 'at': '2026-12-10T00:00:00+07:00', 'areas': ['KV1'], 'complete': True})

        def rpc(name, **p):
            if name == 'pickup_dual_status':
                return None
            raise ControlError(name, 400, 'P0001')

        self.boundary.control.rpc = rpc
        with self.assertRaises(ControlError):
            publish_pickup(self.boundary, self.j, ('KV1',), self.prepare)
        self.assertEqual(self.j.db.execute('SELECT state FROM intents').fetchone()[0], 'failed')
        self.assertIsNotNone(self.j.get('fixture'))

    def test_incomplete_pickup_snapshot_rejected(self):
        with self.assertRaises(ValueError):
            publish_pickup(self.boundary, self.j, ('KV1',), lambda: ([{'tracking_id': 'x'}], {'source_complete': False}))
        self.assertIsNone(self.j.get('fixture'))

    def test_real_control_allowlist_and_compact_transport_preserve_every_record(self):
        import json
        from sdd_data.source_control import Control
        control = Control(SimpleNamespace(supabase_url='https://example.invalid', supabase_key='fixture'))
        self.addCleanup(control.close)
        calls = []

        def post(url, **kwargs):
            calls.append((url, json.loads(kwargs['data']), kwargs['timeout']))
            return SimpleNamespace(ok=True, content=b'1', json=lambda: 1)

        with patch.object(control.session, 'post', side_effect=post):
            control.rpc('pickup_dual_status', p_job='fixture')
            # Equal dimension groups must not deduplicate member records.
            rows = [{'tracking_id': str(n), 'shipment_id': str(n), 'status': 'Assigned',
                     'full_address': 'synthetic Unicode \u0111\u1ecba ch\u1ec9', 'area': 'KV1'} for n in range(3)]
            control.rpc('publish_central_pickup', p_job='fixture', p_worker='worker',
                        p_rows=rows, p_snapshot='fixture', p_at='2026-12-10T15:00:00+07:00',
                        p_areas=['KV1'], p_complete=True)
        self.assertTrue(calls[0][0].endswith('/rpc/pickup_dual_status'))
        self.assertTrue(calls[1][0].endswith('/rpc/publish_central_pickup_compact'))
        self.assertEqual(len(calls[1][1]['p_records']), 3)
        self.assertEqual(len(calls[1][1]['p_groups']), 1)
        self.assertEqual([r[0] for r in calls[1][1]['p_records']], ['0', '1', '2'])
        self.assertEqual(calls[1][1]['p_at'], '2026-12-10T15:00:00+07:00')
        self.assertEqual(calls[1][2], (7, 150))

    def test_source_job_routes_pickup_inventory_dual_pending_retry(self):
        data_dir = Path(self.temp.name) / 'data'
        data_dir.mkdir(parents=True, exist_ok=True)
        (data_dir / 'pickup-dual.enabled').write_text('1', encoding='utf-8')
        cancel_file = Path(self.temp.name) / 'cancel.flag'
        attempts = []

        class FakeControl:
            def __init__(self, _settings):
                self.url = 'https://example.invalid/rest/v1/'

            def rpc(self, name, **p):
                attempts.append((name, p))
                if name == 'pulse_data_source_job':
                    return {'status': 'RUNNING'}
                if name == 'begin_data_source_inventory':
                    return {'id': 'legacy-1', 'worker_id': 'legacy-w'}
                if name == 'pickup_dual_status':
                    return {'state': 'pending', 'source_committed': True, 'cloudflare_committed': False}
                if name == 'begin_data_source_publish':
                    return True
                return True

            def close(self):
                pass

        from dataclasses import dataclass

        @dataclass(frozen=True)
        class FakeSettings:
            supabase_url: str = 'https://example.invalid'
            supabase_key: str = 'k'
            areas: tuple = ('KV1',)
            workers: int = 2
            inventory_workers: int = 2

        fake_settings = FakeSettings()
        with patch.dict(source_job.execute.__kwdefaults__, {'root': Path(self.temp.name)}), \
             patch.object(source_job, 'Settings', SimpleNamespace(load=lambda: fake_settings)), \
             patch.object(source_job, 'Control', FakeControl), \
             patch.object(source_job, 'configure_logging'), \
             patch.object(sys, 'argv', ['source_job', '--job', '11111111-1111-1111-1111-111111111111', '--worker', 'w1', '--source', 'pickup_inventory', '--day', '2026-12-10', '--cancel-file', str(cancel_file), '--attempt', '0']):
            code = source_job.main()
        self.assertEqual(code, 75)
        self.assertTrue(any(n == 'complete_data_source_attempt' and p.get('p_outcome') == 'RETRY' and p.get('p_reason') == 'dual_pending' for n, p in attempts))
