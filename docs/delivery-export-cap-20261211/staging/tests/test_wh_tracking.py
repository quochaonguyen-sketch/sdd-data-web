import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import Mock, patch

from sdd_data.transform import TZ
from sdd_data.wh_tracking import WhClient, build_rows, pending_receive_timestamp, prepare_wh, load_wh_cache, save_wh_cache
from sdd_data.source_job import execute


def order(sid='TEST001', status=1, **kwargs):
    return {'shipment_id': sid, 'order_status': status, 'create_time': 1793930400,
            'buyer_addr_district': 'Quận 1', 'lowest_buyer_address_name': 'Phường Bến Nghé',
            'on_hold_times': 0, **kwargs}


class WhTests(unittest.TestCase):
    def client(self, pages):
        client = object.__new__(WhClient)
        client.settings = Mock(station_id='4232')
        client.post = Mock(side_effect=pages)
        client.fetch_window = Mock(return_value=[])
        return client

    def test_exact_dual_payload_and_no_volume_account_filter(self):
        client = self.client([])
        self.assertEqual(client.payload(2), {'count': 24, 'high_value': 1, 'page_no': 1,
            'pickup_station_ids': '5521', 'station_ids': '4232', 'order_status': '0,7,6,58'})
        self.assertEqual(client.payload(1)['current_station_ids'], '4232')
        self.assertNotIn('station_ids', client.payload(1))
        self.assertNotIn('order_account', client.payload(1))

    def test_pages_can_be_short_but_must_match_total_and_ids(self):
        pages = [{'list': [order()], 'total': 2}, {'list': [order('TEST002')], 'total': 2}]
        self.assertEqual(len(self.client(pages).fetch_api(1)), 2)
        broken = [{'list': [order()], 'total': 2}, {'list': [order()], 'total': 2}]
        with self.assertRaisesRegex(RuntimeError, 'không xác minh'):
            self.client(broken * 2).fetch_api(1)
        self.assertEqual(self.client([{'list': [], 'total': 0}]).fetch_api(2), [])

    def test_changed_total_retries_whole_snapshot(self):
        client = self.client([{'list': [order()], 'total': 2}, {'list': [], 'total': 1},
                              {'list': [order()], 'total': 1}])
        self.assertEqual(len(client.fetch_api(1)), 1)
        self.assertEqual([c.args[0]['page_no'] for c in client.post.call_args_list], [1, 2, 1])

    def test_tracking_uses_latest_nested_status_even_with_empty_message(self):
        ts = 1793930400
        self.assertEqual(pending_receive_timestamp([{'status': 7, 'timestamp': ts,
            'children': [{'status': '7', 'timestamp': ts + 60, 'message': ''}]}]),
            datetime.fromtimestamp(ts + 60, TZ).isoformat())
        self.assertIsNone(pending_receive_timestamp([{'status': 7, 'timestamp': 'bad'}]))

    def test_soc_received_is_cached_separately_without_overwriting_pending(self):
        client=object.__new__(WhClient)
        client.cache={}
        ts=1793930400
        client.tracking_events=Mock(return_value=[{'status':8,'timestamp':ts+60},{'status':7,'timestamp':ts}])
        self.assertEqual(client.tracking('FIXTURE'),datetime.fromtimestamp(ts,TZ).isoformat())
        self.assertEqual(client.cache['soc_received']['FIXTURE'],datetime.fromtimestamp(ts+60,TZ).isoformat())
        client.tracking_events.return_value=[{'status':8,'timestamp':ts}]
        self.assertIsNone(client.tracking('FALLBACK'))
        self.assertEqual(client.cache['soc_received']['FALLBACK'],datetime.fromtimestamp(ts,TZ).isoformat())

    def test_soc_returned_from_station_search_supersedes_active_status(self):
        returned = order('RETURNED', 6)
        client = self.client([{'list': [returned], 'total': 1}])
        self.assertEqual(client.fetch_api(2), [returned])

        client = Mock()
        old_return = order('OLD_RETURN', 6)
        client.fetch_api.side_effect = [[order('RETURNED', 2)], [returned, old_return]]
        day = datetime(2026, 11, 23, 10, 0, tzinfo=TZ)
        client.tracking_events.side_effect = lambda sid: [
            {'status': 6, 'timestamp': int(day.timestamp()) - (86400 if sid == 'OLD_RETURN' else 0)},
        ]
        settings = Mock(workers=4, station_id='4232')
        with tempfile.TemporaryDirectory() as folder, \
                patch('sdd_data.wh_tracking.load_coverage', return_value={}), \
                patch('sdd_data.wh_tracking.datetime', wraps=datetime) as clock, \
                patch('sdd_data.wh_tracking.WhClient', return_value=client):
            clock.now.return_value = day
            rows, _ = prepare_wh(settings, Path(folder))
        self.assertEqual([(row['shipment_id'], row['raw_status']) for row in rows],
                         [('RETURNED', 'return_SOC_Returned')])
        client.tracking.assert_not_called()

    def test_adaptive_windows_avoid_offset_pagination(self):
        a, b = order(create_time=1), order('TEST002', create_time=2)
        client = self.client([{'total': 2, 'list': [a]}, {'total': 1, 'list': [a]}, {'total': 1, 'list': [b]}])
        del client.fetch_window
        self.assertEqual(client.fetch_window(1, 1, 2), [a, b])
        client = self.client([{'total': 1, 'list': [order(create_time=3)]}])
        with self.assertRaisesRegex(RuntimeError, 'không tuân thủ'):
            WhClient.fetch_window(client, 1, 1, 2)

    def test_return_soc_received_58_uses_tracking_time_and_overrides_active(self):
        returned = order('RETURN_58', 58)
        client = self.client([{'list':[returned], 'total':1}])
        self.assertEqual(client.fetch_api(2), [returned])
        client = Mock()
        client.fetch_api.side_effect = [[order('RETURN_58',2)], [returned]]
        day = datetime(2026,12,7,10,0,tzinfo=TZ)
        client.tracking_events.return_value = [{'status':58,'timestamp':int(day.timestamp())},
                                               {'status':7,'timestamp':int(day.timestamp())-3600}]
        with tempfile.TemporaryDirectory() as folder, \
                patch('sdd_data.wh_tracking.load_coverage',return_value={}), \
                patch('sdd_data.wh_tracking.datetime',wraps=datetime) as clock, \
                patch('sdd_data.wh_tracking.WhClient',return_value=client):
            clock.now.return_value = day
            rows,_ = prepare_wh(Mock(workers=1,station_id='4232'),Path(folder))
        self.assertEqual([(r['shipment_id'],r['raw_status']) for r in rows],
                         [('RETURN_58','return_SOC_Returned')])

    def test_current_day_filter_and_current_web_geography(self):
        day = date(2026, 11, 6)
        today = int(datetime(2026, 11, 6, tzinfo=TZ).timestamp())
        rows = build_rows([order(), order('DONE', 4, delivered_time=today),
                           order('OLD', 4, delivered_time=today-1),
                           order('UNKNOWN', 7, buyer_addr_district='', lowest_buyer_address_name='')], {}, day)
        self.assertEqual([r['shipment_id'] for r in rows], ['TEST001', 'DONE', 'UNKNOWN'])
        self.assertEqual(rows[0]['area'], 'KV4')
        self.assertEqual(rows[0]['attempt'], 0)
        self.assertEqual(rows[2]['area'], 'UNRESOLVED')
        for bad in ([order(), order()], [order(status=4)], [order(on_hold_times='bad')]):
            with self.assertRaises(ValueError):
                build_rows(bad, {}, day)

    def test_dual_merge_and_failed_enrichment_never_publishes(self):
        with tempfile.TemporaryDirectory() as folder:
            client = Mock()
            client.fetch_api.side_effect = [[order()], [order(status=7)]]
            client.tracking.return_value = None
            settings = Mock(workers=4)
            with patch('sdd_data.wh_tracking.load_coverage', return_value={}), patch('sdd_data.wh_tracking.WhClient', return_value=client):
                rows, _ = prepare_wh(settings, Path(folder))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['raw_status'], 'LMhub_received')
            client.tracking.assert_called_once_with('TEST001')
            boundary = Mock(publishing=False, job='job', worker='worker')
            with patch('sdd_data.wh_tracking.prepare_wh', side_effect=RuntimeError('incomplete')):
                with self.assertRaises(RuntimeError):
                    execute(settings, 'wh_tracking', '2026-11-06', boundary, root=Path(folder))
            boundary.begin.assert_not_called()
            boundary.control.rpc.assert_not_called()
            boundary.begin.side_effect = lambda: setattr(boundary, 'publishing', True)
            with patch('sdd_data.wh_tracking.prepare_wh', return_value=([], datetime.now(TZ))):
                execute(settings, 'wh_tracking', '2026-11-06', boundary, root=Path(folder))
            self.assertEqual(boundary.control.rpc.call_args.args[0], 'publish_wh_tracking')

    def test_archive_route_publishes_after_the_queue_grants_the_job(self):
        settings = Mock(wh_archive_enabled=True)
        boundary = Mock(job="test-job")
        stamp = datetime.now(TZ)
        rows = [{"shipment_id": "HV001"}]
        with tempfile.TemporaryDirectory() as folder, \
                patch("sdd_data.wh_tracking.prepare_wh", return_value=(rows, stamp)), \
                patch("sdd_data.wh_archive.publish_wh_archive") as publish:
            publish.side_effect = lambda *args: boundary.begin.assert_called_once_with()
            execute(settings, "wh_tracking", stamp.date().isoformat(), boundary, root=Path(folder))
            publish.assert_called_once_with(settings, boundary.job, stamp.date().isoformat(), rows, stamp)
        boundary.control.rpc.assert_not_called()

    def test_archive_publish_keeps_a_newer_snapshot(self):
        from sdd_data.wh_archive import publish_wh_archive

        stamp = datetime.now(TZ)
        settings = Mock(station_id="4232", supabase_url="https://primarytest.supabase.co",
                        wh_archive_url="https://archivetest.supabase.co", wh_archive_key="test-key")
        with patch("sdd_data.wh_archive.requests.Session") as session_factory:
            session = session_factory.return_value.__enter__.return_value
            session.request.return_value.json.return_value = [
                {"version": "wh-full:current", "snapshot_at": stamp.isoformat()}
            ]
            publish_wh_archive(settings, "test-job", stamp.date().isoformat(), [], stamp)
            session.request.assert_called_once()
            self.assertEqual(session.request.call_args.args[0], "GET")
            self.assertTrue(session.request.call_args.args[1].startswith(settings.wh_archive_url))

    def test_archive_publish_writes_a_complete_snapshot(self):
        from sdd_data.wh_archive import publish_wh_archive

        stamp = datetime.now(TZ)
        settings = Mock(station_id="4232", supabase_url="https://primarytest.supabase.co",
                        wh_archive_url="https://archivetest.supabase.co", wh_archive_key="test-key")
        orders = [{"shipment_id": "HV001", "raw_status": "Onhold", "attempt": 1}]
        with patch("sdd_data.wh_archive.requests.Session") as session_factory:
            session = session_factory.return_value.__enter__.return_value
            read_response, write_response = Mock(), Mock()
            read_response.json.return_value = []
            write_response.json.return_value = [{"version": f"wh-full:test-job:{stamp.isoformat()}"}]
            session.request.side_effect = [read_response, write_response]
            publish_wh_archive(settings, "test-job", stamp.date().isoformat(), orders, stamp)
            self.assertEqual(session.request.call_args.args[0], "POST")
            self.assertEqual(session.request.call_args.kwargs["json"]["payload"]["orders"], orders)

    def test_fetch_api_checks_active_orders_after_past_delivered_boundary(self):
        day = date(2026, 11, 6)
        today_ts = int(datetime(2026, 11, 6, 12, 0, tzinfo=TZ).timestamp())
        yesterday_ts = int(datetime(2026, 11, 5, 15, 0, tzinfo=TZ).timestamp())

        p1 = [
            order('ACTIVE', status=2),
            order('TODAY_DELIV', status=4, delivered_time=today_ts),
            order('YESTERDAY_DELIV', status=4, delivered_time=yesterday_ts),
        ]
        client = self.client([
            {'list': p1, 'total': 1000},
            {'list': [p1[0], order('ACTIVE_OLDER')], 'total': 2},
        ])
        client.day = day
        client.cache = {'day': day.isoformat(), 'known_past_delivered': set()}

        rows = client.fetch_api(1)
        self.assertEqual([r['shipment_id'] for r in rows], ['ACTIVE', 'ACTIVE_OLDER', 'TODAY_DELIV'])
        self.assertEqual([c.args[0]['order_status'] for c in client.post.call_args_list], ['1,2,5,4', '1,2,5'])
        self.assertEqual([c.args[0]['page_no'] for c in client.post.call_args_list], [1, 1])
        self.assertIn('YESTERDAY_DELIV', client.cache['known_past_delivered'])

    def test_prepare_wh_caches_soc_pending_and_skips_refetch(self):
        with tempfile.TemporaryDirectory() as folder, patch("sdd_data.wh_tracking.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 11, 6, 12, 30, tzinfo=TZ)
            today_ts = int(datetime(2026, 11, 6, 12, 0, tzinfo=TZ).timestamp())
            ord1 = order('ORD1', status=4, delivered_time=today_ts)
            client = Mock()
            client.fetch_api.side_effect = [[ord1], []]
            client.tracking.return_value = '2026-11-06T10:00:00+07:00'
            settings = Mock(workers=4, station_id='4232')

            with patch('sdd_data.wh_tracking.load_coverage', return_value={}), patch('sdd_data.wh_tracking.WhClient', return_value=client):
                rows, _ = prepare_wh(settings, Path(folder))

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['soc_pending_at'], '2026-11-06T10:00:00+07:00')
            client.tracking.assert_called_once_with('ORD1')

            client.tracking.reset_mock()
            client.fetch_api.side_effect = [[ord1], []]
            with patch('sdd_data.wh_tracking.load_coverage', return_value={}), patch('sdd_data.wh_tracking.WhClient', return_value=client):
                rows2, _ = prepare_wh(settings, Path(folder))

            self.assertEqual(len(rows2), 1)
            self.assertEqual(rows2[0]['soc_pending_at'], '2026-11-06T10:00:00+07:00')
            client.tracking.assert_not_called()

    def test_cache_day_rollover_moves_delivered_to_past(self):
        with tempfile.TemporaryDirectory() as folder:
            cache_file = Path(folder) / 'data' / 'wh-tracking-4232.json'
            today = date(2026, 11, 6)
            save_wh_cache(cache_file, {
                'day': '2026-11-05',
                'soc_pending': {'ORD_OLD': '2026-11-05T10:00:00+07:00'},
                'known_past_delivered': {'ORD_ANCIENT'},
                'delivered_today': {'ORD_OLD': {'shipment_id': 'ORD_OLD'}}
            })

            loaded = load_wh_cache(cache_file, today)
            self.assertEqual(loaded['day'], '2026-11-06')
            self.assertIn('ORD_OLD', loaded['known_past_delivered'])
            self.assertIn('ORD_ANCIENT', loaded['known_past_delivered'])
            self.assertEqual(loaded['delivered_today'], {})
            self.assertEqual(loaded['soc_pending']['ORD_OLD'], '2026-11-05T10:00:00+07:00')


if __name__ == '__main__':
    unittest.main()
