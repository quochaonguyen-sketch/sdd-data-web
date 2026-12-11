import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from sdd_data.onhold_daily import (
    OnholdClient, aggregate, load_station_riders, prepare_onhold,
    prepare_onhold_observations, select_onhold_rider, verify_external_riders,
)
from sdd_data.transform import TZ


DAY = datetime.now(TZ).date()
STAMP = int(datetime.combine(DAY, datetime.min.time(), TZ).timestamp())
SETTINGS = SimpleNamespace(station_id='4232', areas=('KV1', 'KV2'), workers=2)


def order(**values):
    return {'shipment_id': 'SYNTHETIC-A', 'order_status': 5,
            'delivering_time': STAMP+100, 'on_hold_time': STAMP+200,
            'current_station_received_time': STAMP+300, 'current_station_id': 9,
            'driver_id': 999, 'driver_name': 'Unrelated assignment', **values}


def event(**values):
    return {'driver_id': 101, 'driver_name': 'Synthetic rider',
            'ctime': STAMP+200, 'sequence': 2, 'order_id': 'internal-id', **values}


class RiderSelectionTests(unittest.TestCase):
    def test_exact_occurrence_not_any_historical_member_or_latest_list_item(self):
        row = order()
        selected = select_onhold_rider([
            event(ctime=STAMP+400, driver_id=303), event(driver_id=202),
            event(ctime=STAMP+150, driver_id=101),
        ], row)
        self.assertEqual(selected['driver_id'], '202')

    def test_same_timestamp_uses_highest_numeric_sequence_and_normalizes_id(self):
        selected = select_onhold_rider([event(sequence=9), event(sequence=10, driver_id='00202')], order())
        self.assertEqual(selected['driver_id'], '202')

    def test_missing_malformed_unmatched_and_ambiguous_are_errors(self):
        cases = [[], None, [None], [event(ctime=0)], [event(ctime=STAMP+1)],
                 [event(driver_id=0)], [event(driver_id='name')],
                 [event(), event(driver_id=202)], [event(), event(sequence=None)]]
        for events in cases:
            with self.subTest(events=events), self.assertRaisesRegex(RuntimeError, 'OH verification'):
                select_onhold_rider(events, order())

    def test_millisecond_ctime_matches_seconds(self):
        self.assertEqual(select_onhold_rider([event(ctime=(STAMP+200)*1000)], order())['driver_id'], '101')


class VerificationFlowTests(unittest.TestCase):
    def run_scan(self, rows, events):
        client = Mock()
        client.fetch.return_value = rows
        client.recipient_onhold.return_value = events
        with patch('sdd_data.onhold_daily.load_coverage', return_value={}), \
             patch('sdd_data.onhold_daily.OnholdClient', return_value=client), \
             patch('sdd_data.onhold_daily.load_station_riders', return_value={'101'}) as roster:
            result = prepare_onhold_observations(SETTINGS, DAY)
        return result, client, roster

    def test_current_station_known_roster_id_normalized_without_detail(self):
        (events, _), client, roster = self.run_scan([order(current_station_id=4232,driver_id='00101')], [])
        self.assertEqual(events[0]['rider_code'], '101')
        client.recipient_onhold.assert_not_called()
        roster.assert_called_once()

    def test_current_station_outside_driver_is_checked_and_excluded(self):
        (events, stats), client, _ = self.run_scan([order(current_station_id=4232)], [event(driver_id=202)])
        self.assertEqual(events, [])
        self.assertEqual(stats['excluded'], 1)
        client.recipient_onhold.assert_called_once()

    def test_current_station_missing_driver_is_rescued_from_exact_event(self):
        (events, _), client, _ = self.run_scan([order(current_station_id=4232,driver_id=0)], [event()])
        self.assertEqual(events[0]['rider_code'], '101')
        client.recipient_onhold.assert_called_once()

    def test_current_station_unknown_driver_api_error_never_publishes(self):
        with self.assertRaisesRegex(RuntimeError, 'missing On_Hold event'):
            self.run_scan([order(current_station_id=4232,driver_id=0)], [])

    def test_station_id_takes_priority_over_conflicting_name(self):
        (_, stats), client, roster = self.run_scan([order(current_station_name='52-HCM SDD-01 Hub')], [event()])
        self.assertEqual(stats['excluded'], 0)
        client.recipient_onhold.assert_called_once()
        roster.assert_called_once()

    def test_external_member_uses_event_driver_instead_of_current_assignment(self):
        (events, stats), client, roster = self.run_scan([order()], [event()])
        self.assertEqual(events[0]['rider_code'], '101')
        self.assertEqual(events[0]['rider_name'], 'Synthetic rider')
        self.assertEqual(stats['excluded'], 0)
        client.recipient_onhold.assert_called_once_with('SYNTHETIC-A')
        roster.assert_called_once_with(SETTINGS)

    def test_outside_driver_with_same_name_excluded_even_with_historical_member(self):
        (events, stats), _, _ = self.run_scan([order()], [event(ctime=STAMP+150), event(driver_id=202)])
        self.assertEqual(events, [])
        self.assertEqual(stats['excluded'], 1)

    def test_verified_event_missing_name_does_not_reuse_unrelated_assignment_name(self):
        (events, _), _, _ = self.run_scan([order(rider_name='Unrelated alias')], [event(driver_name='')])
        self.assertEqual(events[0]['rider_code'], '101')
        self.assertEqual(events[0]['rider_name'], 'Chưa rõ rider')

    def test_receive_time_never_excludes_external_station_before_rider_verification(self):
        for received in (None, STAMP-86400, STAMP+100):
            with self.subTest(received=received):
                (events, _), client, roster = self.run_scan([order(current_station_received_time=received)], [event()])
                self.assertEqual(events[0]['rider_code'], '101')
                client.recipient_onhold.assert_called_once()
                roster.assert_called_once()

    def test_external_missing_hold_time_is_unverified_error_not_silent_exclusion(self):
        with self.assertRaisesRegex(RuntimeError, 'missing On_Hold event'):
            self.run_scan([order(on_hold_time=None)], [event()])

    def test_scan_cache_deduplicates_shipment_and_concurrency_is_bounded(self):
        client = Mock()
        client.recipient_onhold.return_value = [event()]
        with patch('sdd_data.onhold_daily.load_station_riders', return_value={'101'}), \
             patch('sdd_data.onhold_daily.ThreadPoolExecutor') as pool:
            pool.return_value.__enter__.return_value.map.side_effect = lambda fn, items: map(fn, items)
            result = verify_external_riders(client, [order(), order()], SETTINGS, DAY)
        pool.assert_called_once_with(max_workers=2)
        self.assertEqual(len(result), 1)
        client.recipient_onhold.assert_called_once()

    def test_pivot_path_also_verifies(self):
        client = Mock()
        client.fetch.return_value = [order()]
        client.recipient_onhold.return_value = [event(driver_id=202)]
        with patch('sdd_data.onhold_daily.load_coverage', return_value={}), \
             patch('sdd_data.onhold_daily.OnholdClient', return_value=client), \
             patch('sdd_data.onhold_daily.load_station_riders', return_value={'101'}):
            pivot, stats = prepare_onhold(SETTINGS, DAY)
        self.assertEqual(pivot, [])
        self.assertEqual(stats['excluded'], 1)

    def test_raw_aggregate_cannot_bypass_verification(self):
        with self.assertRaisesRegex(RuntimeError, 'verification required'):
            aggregate([order()], {}, DAY, '4232', 'Home')

    def test_missing_event_or_api_or_roster_failure_stops_before_publication(self):
        from sdd_data.source_job import execute
        for failure in ('empty', 'api', 'roster'):
            client, boundary = Mock(), Mock(publishing=False)
            client.fetch.return_value = [order()]
            client.recipient_onhold.return_value = []
            if failure == 'api':
                client.recipient_onhold.side_effect = RuntimeError('OH recipient_info: unavailable')
            with self.subTest(failure=failure), \
                 patch('sdd_data.onhold_daily.load_coverage', return_value={}), \
                 patch('sdd_data.onhold_daily.OnholdClient', return_value=client), \
                 patch('sdd_data.onhold_daily.load_station_riders', return_value={'101'}) as roster, \
                 patch('sdd_data.source_job.datetime') as clock:
                clock.now.return_value = datetime.combine(DAY, datetime.min.time(), TZ).replace(hour=12)
                if failure == 'roster':
                    roster.side_effect = RuntimeError('OH roster: unavailable')
                with self.assertRaises(RuntimeError):
                    execute(SETTINGS, 'onhold_daily', DAY.isoformat(), boundary)
            boundary.begin.assert_not_called()
            boundary.control.rpc.assert_not_called()
            client.close.assert_called_once()


class RosterTests(unittest.TestCase):
    def test_trusted_profile_codes_scoped_by_kv_paginated_and_inactive_retained(self):
        store = Mock()
        store.request.side_effect = [
            [{'rider_code': '00101', 'kv': 'KV1', 'status': 'inactive'}] * 500,
            [{'rider_code': '202', 'kv': 'KV5'}, {'rider_code': '303', 'kv': 'KV2'},
             {'rider_code': 'name', 'kv': 'KV1'}],
        ]
        with patch('sdd_data.onhold_daily.OnholdRosterStore', return_value=store):
            self.assertEqual(load_station_riders(SETTINGS), {'101', '303'})
        self.assertEqual(store.request.call_args.args[2]['offset'], '500')
        store.session.close.assert_called_once()

    def test_empty_roster_and_other_hub_are_errors(self):
        with patch('sdd_data.onhold_daily.OnholdRosterStore') as cls:
            cls.return_value.request.return_value = []
            with self.assertRaisesRegex(RuntimeError, 'no station driver'):
                load_station_riders(SETTINGS)
            with self.assertRaisesRegex(RuntimeError, 'scoped to hub'):
                load_station_riders(SimpleNamespace(station_id='other'))


class RecipientApiTests(unittest.TestCase):
    def client(self):
        client = object.__new__(OnholdClient)
        client.session = Mock(return_value=Mock())
        return client

    def response(self, body, status=200):
        return Mock(status_code=status, json=Mock(return_value=body))

    def test_endpoint_parameters_timeout_and_valid_empty_list(self):
        client = self.client()
        client.session().get.return_value = self.response({'retcode': 0, 'data': {'recipient': {'On_Hold': []}}})
        self.assertEqual(client.recipient_onhold('SYNTHETIC'), [])
        call = client.session().get.call_args
        self.assertTrue(call.args[0].endswith('/order/detail/recipient_info'))
        self.assertEqual(call.kwargs['params'], {'shipment_id': 'SYNTHETIC', 'station_type': 12})
        self.assertEqual(call.kwargs['timeout'], (10, 30))
        self.assertFalse(call.kwargs['allow_redirects'])

    @patch('sdd_data.onhold_daily.wait_before_retry')
    def test_timeout_and_rate_limit_retry_then_success(self, wait):
        client = self.client()
        client.session().get.side_effect = [requests.Timeout(), self.response({}, 429),
            self.response({'retcode': 0, 'data': {'recipient': {'On_Hold': [event()]}}})]
        self.assertEqual(client.recipient_onhold('SYNTHETIC'), [event()])
        self.assertEqual(wait.call_count, 2)

    @patch('sdd_data.onhold_daily.wait_before_retry')
    def test_timeout_retry_is_bounded_and_redacted(self, wait):
        client = self.client()
        client.session().get.side_effect = requests.Timeout('sensitive-url')
        with self.assertRaisesRegex(RuntimeError, 'connection failed') as raised:
            client.recipient_onhold('SYNTHETIC')
        self.assertNotIn('sensitive', str(raised.exception))
        self.assertEqual(client.session().get.call_count, 3)

    @patch('sdd_data.onhold_daily.wait_before_retry')
    def test_retcode_rate_limit_bounded_and_preserves_source_retry_classification(self, wait):
        from sdd_data.retry import retry_reason
        client = self.client()
        client.session().get.return_value = self.response({'retcode': 90309999})
        with self.assertRaisesRegex(RuntimeError, '90309999') as raised:
            client.recipient_onhold('SYNTHETIC')
        self.assertEqual(client.session().get.call_count, 3)
        self.assertEqual(wait.call_count, 2)
        self.assertEqual(retry_reason(raised.exception), 'upstream')

    def test_failed_retcode_missing_payload_invalid_json_and_http_rejected(self):
        responses = [self.response({'retcode': 1, 'message': 'sensitive-data'}),
                     self.response({'retcode': 0, 'data': {}}), self.response(None),
                     self.response({}, 403), self.response({}, 500),
                     Mock(status_code=200, json=Mock(side_effect=ValueError()))]
        for response in responses:
            client = self.client()
            client.session().get.return_value = response
            with self.subTest(response=response), patch('sdd_data.onhold_daily.wait_before_retry'), \
                 self.assertRaises(RuntimeError) as raised:
                client.recipient_onhold('SYNTHETIC')
            self.assertNotIn('sensitive-data', str(raised.exception))

    @patch('sdd_data.onhold_daily.wait_before_retry')
    def test_authenticated_403_is_rate_limit_not_invalid_login(self, wait):
        client = self.client()
        client.session().get.side_effect = [self.response({'is_login':True,'retcode':90309999},403),
            self.response({'retcode':0,'data':{'recipient':{'On_Hold':[]}}})]
        self.assertEqual(client.recipient_onhold('SYNTHETIC'),[])
        wait.assert_called_once()


if __name__ == '__main__':
    unittest.main()
