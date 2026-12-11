import unittest
from sdd_data.onhold_month_audit import classify, normalize_driver, read_history
from unittest.mock import Mock


class AuditTests(unittest.TestCase):
    def order(self, **extra):
        return {'report_date':'2026-12-01','order_key':'a','order_code':'fixture',
                'rider_code':'unknown','created_at':'2026-12-01T06:00:00Z',
                'onhold_at':'2026-12-01T05:00:00Z',**extra}

    def events(self, driver):
        return [{'ctime':1796101200,'sequence':1,'driver_id':driver}]

    def test_exact_event_membership_applies_regardless_of_current_station(self):
        for station in ['4232','9',None]:
            self.assertEqual(classify(self.order(current_station_id=station),self.events('00101'),{'101'})['decision'],'rescue')
            self.assertEqual(classify(self.order(current_station_id=station),self.events(999),{'101'})['decision'],'exclude')

    def test_missing_time_never_guesses_latest_event_or_rider_name(self):
        self.assertEqual(classify(self.order(onhold_at=None),self.events(999),{'101'})['reason'],'missing_onhold_at')

    def test_empty_conflicting_or_different_time_are_retained_unverified(self):
        for events in [[],[{'ctime':1,'driver_id':999}],self.events(999)+self.events(101)]:
            self.assertEqual(classify(self.order(),events,{'101'})['decision'],'unverified')

    def test_future_event_not_used_for_saved_observation(self):
        self.assertEqual(classify(self.order(created_at='2026-12-01T04:00:00Z'),self.events(999),{'101'})['reason'],'event_after_capture')

    def test_event_on_another_report_day_is_not_changed(self):
        row=self.order(onhold_at='2026-11-30T05:00:00Z')
        self.assertEqual(classify(row,self.events(999),{'101'})['reason'],'event_outside_report_day')

    def test_id_normalization_never_accepts_names_or_zero(self):
        self.assertEqual(normalize_driver(' 00101 '),'101')
        for value in [None,'unknown','0','name','１２３']:
            self.assertIsNone(normalize_driver(value))

    def test_sls_alias_resolves_only_from_exact_unique_search_match(self):
        client=Mock()
        client.recipient_onhold.side_effect=[RuntimeError('missing event'),self.events(101)]
        client.post.return_value={'total':1,'list':[{'shipment_id':'canonical','sls_tracking_number':'alias'}]}
        sid,events=read_history(client,'alias')
        self.assertEqual(sid,'canonical')
        self.assertEqual(events,self.events(101))
        self.assertEqual(client.recipient_onhold.call_args_list[-1].args,('canonical',))

    def test_alias_cannot_be_guessed_from_an_unrelated_or_ambiguous_search(self):
        for body in [{'total':2,'list':[]},{'total':1,'list':[{'shipment_id':'unrelated'}]}]:
            client=Mock();client.recipient_onhold.side_effect=RuntimeError('missing event')
            client.post.return_value=body
            with self.assertRaisesRegex(RuntimeError,'OH audit:'):
                read_history(client,'alias')


if __name__=='__main__':unittest.main()
