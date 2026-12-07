import unittest
from datetime import datetime, timedelta

from sdd_data.transform import TZ
from sdd_data.wh_terminal import reconcile_wh_terminal, terminal_event
from types import SimpleNamespace
from unittest.mock import Mock, patch


class WhTerminalTests(unittest.TestCase):
    def test_backfill_rechecks_orders_without_hub_receipt(self):
        handover = datetime.now(TZ) - timedelta(hours=2)
        delivered = int((handover + timedelta(hours=1)).timestamp())
        candidates = [
            {'shipment_id': 'WAITING', 'tracking_since': handover.isoformat()},
            {'shipment_id': 'CREATED', 'tracking_since': None},
        ]
        control = Mock()
        control.rpc.side_effect = [candidates, 1, []]
        settings = SimpleNamespace(station_id='4232', wh_archive_enabled=False, workers=1)
        with patch('sdd_data.wh_terminal.WhClient') as client:
            client.return_value.tracking_events.side_effect = [[{'status': '4', 'timestamp': delivered}], []]
            reconcile_wh_terminal(settings, control, backfill=True)
            self.assertEqual([call.args[0] for call in client.return_value.tracking_events.call_args_list], ['WAITING', 'CREATED'])
        query, record, next_query = control.rpc.call_args_list
        self.assertIn('p_checked_before', query.kwargs)
        self.assertEqual(query, next_query)
        self.assertEqual(record.kwargs['p_checks'], [
            {'shipment_id': 'WAITING', 'terminal_status': 'Delivered',
             'terminal_at': datetime.fromtimestamp(delivered, TZ).isoformat()},
            {'shipment_id': 'CREATED'},
        ])

    def test_nested_terminal_event_has_to_follow_receipt(self):
        received = datetime.now(TZ) - timedelta(days=2)
        after = int((received + timedelta(hours=5)).timestamp())
        before = int((received - timedelta(hours=1)).timestamp())
        self.assertEqual(terminal_event([{'status': '4', 'timestamp': before}], received), {})
        result = terminal_event([{'status': 5, 'timestamp': before, 'children': [
            {'status': 4, 'timestamp': after},
        ]}], received)
        self.assertEqual(result, {'terminal_status': 'Delivered', 'terminal_at': datetime.fromtimestamp(after, TZ).isoformat()})

    def test_latest_nonterminal_event_does_not_use_old_delivery(self):
        received = datetime.now(TZ) - timedelta(days=2)
        stamp = int((received + timedelta(hours=2)).timestamp())
        events = [{'status': 4, 'timestamp': stamp}, {'status': 10, 'timestamp': stamp + 1}]
        self.assertEqual(terminal_event(events, received), {})
        events.append({'status': 6, 'timestamp': stamp + 2})
        self.assertEqual(terminal_event(events, received)['terminal_status'], 'return_SOC_Returned')

    def test_return_soc_received_58_is_terminal_and_replaces_old_delivery(self):
        since = datetime.now(TZ) - timedelta(days=2)
        stamp = int((since + timedelta(hours=2)).timestamp())
        result = terminal_event([{'status':4,'timestamp':stamp},
                                 {'status':58,'timestamp':stamp+1}], since)
        self.assertEqual(result, {'terminal_status':'return_SOC_Returned',
                                 'terminal_at':datetime.fromtimestamp(stamp+1,TZ).isoformat()})

    def test_auto_reroute_audit_does_not_hide_delivery(self):
        received = datetime.now(TZ) - timedelta(days=2)
        stamp = int((received + timedelta(hours=2)).timestamp())
        delivered = {'status': 4, 'timestamp': stamp}
        reroute = {'status': 648, 'timestamp': stamp + 1, 'message': 'Auto reroute SDD order'}
        for audit_time in (stamp, stamp + 1):
            with self.subTest(audit_time=audit_time):
                self.assertEqual(
                    terminal_event([delivered, {**reroute, 'timestamp': audit_time}], received)['terminal_status'],
                    'Delivered',
                )
        interception = {**reroute, 'message': 'SLS Triggered - Fraud Order Interception'}
        self.assertEqual(terminal_event([delivered, interception], received), {})
        on_hold = {'status': 5, 'timestamp': stamp + 2}
        self.assertEqual(terminal_event([delivered, reroute, on_hold], received), {})
