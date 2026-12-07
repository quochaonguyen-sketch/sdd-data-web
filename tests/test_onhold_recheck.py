import unittest
from types import SimpleNamespace
from unittest.mock import patch
from sdd_data.onhold_recheck import recheck, station_at_capture
from datetime import datetime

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
        self.assertEqual(result['uncertain_non_sdd'],0)

    def test_incomplete_lookup_aborts(self):
        with patch('sdd_data.onhold_recheck.load_station_riders',return_value={'123'}),patch('sdd_data.onhold_recheck.OnholdClient') as client:
            client.return_value.post.return_value={'total':0,'list':[]}
            with self.assertRaisesRegex(RuntimeError,'Incomplete'):
                recheck(SimpleNamespace(station_id='4232'),[{'order_code':'A'}])

    @patch('sdd_data.onhold_recheck.time.sleep')
    def test_prior_day_oh_recovers_exact_event_and_corrects_assignment(self, sleep):
        orders=[{'order_key':'a','order_code':'A','rider_code':'999','hour':-1,
                 'onhold_at':None,'created_at':'2026-12-07T01:00:00Z'}]
        held=1796554800  # 2026-12-06 19:20 Vietnam
        source={'shipment_id':'A','current_station_id':9,'current_station_received_time':held+60,
                'on_hold_time':held}
        with patch('sdd_data.onhold_recheck.load_station_riders',return_value={'123'}),patch('sdd_data.onhold_recheck.OnholdClient') as client:
            client.return_value.post.return_value={'total':1,'list':[source]}
            client.return_value.recipient_onhold.return_value=[{'ctime':held,'driver_id':123,'driver_name':'SDD Rider'}]
            result=recheck(SimpleNamespace(station_id='4232',supabase_url='https://test.supabase.co'),orders)
        self.assertEqual(result['remove_keys'],[])
        self.assertEqual(result['rider_updates'],[{'order_key':'a','rider_code':'123','rider_name':'SDD Rider'}])
        self.assertEqual(result['unverified_events'],0)

    @patch('sdd_data.onhold_recheck.time.sleep')
    def test_missing_same_day_time_does_not_guess_from_source(self, sleep):
        orders=[{'order_key':'a','order_code':'A','rider_code':'999','hour':8,
                 'onhold_at':None,'created_at':'2026-12-07T01:00:00Z'}]
        source={'shipment_id':'A','current_station_id':9,'current_station_received_time':1796554860,
                'on_hold_time':1796554800}
        with patch('sdd_data.onhold_recheck.load_station_riders',return_value={'123'}),patch('sdd_data.onhold_recheck.OnholdClient') as client:
            client.return_value.post.return_value={'total':1,'list':[source]}
            result=recheck(SimpleNamespace(station_id='4232',supabase_url='https://test.supabase.co'),orders)
            client.return_value.recipient_onhold.assert_not_called()
        self.assertEqual(result['rider_updates'],[])
        self.assertEqual(result['unverified_events'],1)

    @patch('sdd_data.onhold_recheck.time.sleep')
    def test_historical_report_day_not_capture_day_controls_missing_time_fallback(self, sleep):
        orders=[{'order_key':'a','order_code':'A','rider_code':'999','hour':-1,
                 'onhold_at':None,'created_at':'2026-12-07T01:00:00Z'}]
        source={'shipment_id':'A','current_station_id':9,'current_station_received_time':1796554860,
                'on_hold_time':1796554800}
        progress=[]
        with patch('sdd_data.onhold_recheck.load_station_riders',return_value={'123'}),patch('sdd_data.onhold_recheck.OnholdClient') as client:
            client.return_value.post.return_value={'total':1,'list':[source]}
            result=recheck(SimpleNamespace(station_id='4232',supabase_url='https://test.supabase.co'),orders,'2026-12-06',lambda done,total:progress.append((done,total)))
            client.return_value.recipient_onhold.assert_not_called()
        self.assertEqual(result['day'],'2026-12-06')
        self.assertEqual(result['unverified_events'],1)
        self.assertEqual(progress,[(1,1)])

    def test_historical_station_requires_latest_unambiguous_physical_receipt(self):
        captured=datetime.fromisoformat('2026-12-07T04:00:00+00:00')
        t=int(captured.timestamp())
        receipt={'status':1,'station_id':9,'timestamp':t-60}
        self.assertEqual(station_at_capture([receipt,{'status':1,'station_id':4232,'timestamp':t+1}],captured),'9')
        self.assertEqual(station_at_capture([receipt,{'status':1,'station_id':4232,'timestamp':t-1}],captured),'4232')
        self.assertIsNone(station_at_capture([receipt,{**receipt,'station_id':4232}],captured))
        self.assertIsNone(station_at_capture([receipt,{'status':999,'station_id':9,'timestamp':t-1}],captured))

    @patch('sdd_data.onhold_recheck.time.sleep')
    def test_later_transfer_can_be_resolved_from_capture_history(self, sleep):
        captured=datetime.fromisoformat('2026-12-07T04:00:00+00:00');t=int(captured.timestamp())
        orders=[{'order_key':'a','order_code':'A','rider_code':'0','hour':10,'created_at':captured.isoformat(),'onhold_at':'2026-12-07T02:00:00Z'}]
        with patch('sdd_data.onhold_recheck.load_station_riders',return_value={'123'}),patch('sdd_data.onhold_recheck.OnholdClient') as client,patch('sdd_data.onhold_recheck.WhClient') as tracking:
            client.return_value.post.return_value={'total':1,'list':[{'shipment_id':'A','current_station_id':8,'current_station_received_time':t+60}]}
            client.return_value.recipient_onhold.return_value=[{'ctime':t-7200,'driver_id':999}]
            tracking.return_value.tracking_events.return_value=[{'status':1,'station_id':9,'timestamp':t-60}]
            result=recheck(SimpleNamespace(station_id='4232',supabase_url='https://test.supabase.co'),orders)
        self.assertEqual(result['remove_keys'],['a'])
        self.assertEqual(result['uncertain_non_sdd'],0)
