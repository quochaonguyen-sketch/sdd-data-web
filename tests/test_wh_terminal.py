import unittest
from datetime import datetime, timedelta

from sdd_data.transform import TZ
from sdd_data.wh_terminal import terminal_event


class WhTerminalTests(unittest.TestCase):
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
        events = [{'status': 4, 'timestamp': stamp}, {'status': 58, 'timestamp': stamp + 1}]
        self.assertEqual(terminal_event(events, received), {})
        events.append({'status': 6, 'timestamp': stamp + 2})
        self.assertEqual(terminal_event(events, received)['terminal_status'], 'return_SOC_Returned')
