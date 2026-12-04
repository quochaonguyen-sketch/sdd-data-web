import unittest
from types import SimpleNamespace
from unittest.mock import patch
from sdd_data.onhold_recheck import recheck

class RecheckTests(unittest.TestCase):
    def test_event_rider_and_later_transfers(self):
        orders=[{'order_key':str(i),'order_code':str(i),'rider_code':'999','onhold_at':'2026-12-04T02:00:00Z','created_at':'2026-12-04T04:00:00Z'} for i in range(4)]
        before=1796353200
        rows=[{'shipment_id':str(i),'current_station_id':s,'current_station_received_time':t} for i,(s,t) in enumerate([(1,before),(1,before),(4232,before),(1,before+7200)])]
        with patch('sdd_data.onhold_recheck.load_station_riders',return_value={'123'}),patch('sdd_data.onhold_recheck.OnholdClient') as client:
            client.return_value.post.return_value={'total':4,'list':rows}
            client.return_value.recipient_onhold.side_effect=lambda sid: [{'ctime':1796349600,'driver_id':999 if sid=='0' else 123}]
            result=recheck(SimpleNamespace(station_id='4232',supabase_url='https://test.supabase.co'),orders)
        self.assertEqual(result['remove_keys'],['0'])
        self.assertEqual(result['uncertain_non_sdd'],1)

    def test_incomplete_lookup_aborts(self):
        with patch('sdd_data.onhold_recheck.load_station_riders',return_value={'123'}),patch('sdd_data.onhold_recheck.OnholdClient') as client:
            client.return_value.post.return_value={'total':0,'list':[]}
            with self.assertRaisesRegex(RuntimeError,'Incomplete'):
                recheck(SimpleNamespace(station_id='4232'),[{'order_code':'A'}])
