import csv
from datetime import datetime
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock

from sdd_data.delivery_export import (CsvContract, CreateWindow, ExportIncomplete, ExportSlice,
    collect_delivery_exports, parse_delivery_csv)
from sdd_data.spx_export import (ExportTaskJournal, SpxExportClient, bounded_task_scan,
    export_scope, require_task_scope)
from sdd_data.transform import TZ


START = int(datetime(2026, 12, 1, tzinfo=TZ).timestamp())
COLUMNS = {'Mã đơn': 'shipment_id', 'Tạo lúc': 'create_time', 'Nhận lúc': 'current_station_received_time',
           'Trạng thái': 'order_status', 'Hub': 'current_station_id', 'Tài xế': 'driver_id', 'Tên tài xế': 'driver_name',
           'Trạm lấy': 'pickup_station_name', 'Zone': 'zone_id', 'Phường': 'receiver_ward_name'}
CONTRACT = CsvContract(COLUMNS, {'LMHub_Received': '1'})
CONDITION = {'create_time': f'{START},{START+1}', 'current_station_ids': '4232', 'order_status': '1'}


def order(identity='A', created=START):
    return {'shipment_id': identity, 'create_time': created, 'current_station_received_time': START + 10,
            'order_status': '1', 'current_station_id': '4232', 'driver_id': '', 'receiver_ward_name': 'Bình Thạnh'}


def csv_bytes(**overrides):
    record = {'Mã đơn': 'A', 'Tạo lúc': str(START), 'Nhận lúc': str(START + 10), 'Trạng thái': 'LMHub_Received',
              'Hub': '4232', 'Tài xế': '', 'Tên tài xế': '', 'Trạm lấy': 'Warehouse Inbound', 'Zone': 'route-a', 'Phường': 'Phường Bình Thạnh,\nViệt Nam', **overrides}
    out = io.StringIO(newline='')
    writer = csv.DictWriter(out, fieldnames=list(COLUMNS));writer.writeheader();writer.writerow(record)
    return out.getvalue().encode('utf-8-sig')


def task(identity=7, state=2, **overrides):
    return {'task_id': identity, 'station_id': 4232, 'biz_name': 'fleet_order', 'export_name': 'export_forward_order',
            'condition': json.dumps(CONDITION), 'export_status': state, 'ctime': 10, 'mtime': 20, **overrides}


class DeliveryExportTests(unittest.TestCase):
    def test_windows_are_disjoint_half_open_and_single_second_cap_fails(self):
        a, b = CreateWindow(START, START + 3).split()
        self.assertEqual((a.start, a.stop, b.start, b.stop), (START, START+1, START+1, START+3))
        with self.assertRaises(ExportIncomplete): CreateWindow(START, START + 1).split()
        with self.assertRaises(ValueError): CreateWindow(START, START)

    def test_unicode_bom_quotes_embedded_newline_and_epoch_seconds(self):
        rows = parse_delivery_csv(csv_bytes(), CONTRACT, CreateWindow(START, START+1), '4232')
        self.assertEqual(rows[0]['receiver_ward_name'], 'Phường Bình Thạnh,\nViệt Nam')
        self.assertEqual(rows[0]['create_time'], START)
        self.assertEqual(rows[0]['order_status'], '1')

    def test_rejects_other_station_status_boundary_and_millisecond_dates(self):
        for changes in [{'Hub': '9999'}, {'Trạng thái': 'Delivered'}, {'Tạo lúc': str(START+1)}, {'Tạo lúc': str(START*1000)}, {'Mã đơn': ''}]:
            with self.subTest(changes=changes), self.assertRaises(ExportIncomplete):
                parse_delivery_csv(csv_bytes(**changes), CONTRACT, CreateWindow(START, START+1), '4232')

    def test_explicit_timezone_contract_and_midnight(self):
        content = csv_bytes(**{'Tạo lúc': '2026-12-01 00:00:00', 'Nhận lúc': '2026-12-01 00:00:10'})
        with self.assertRaises(ExportIncomplete): parse_delivery_csv(content, CONTRACT, CreateWindow(START, START+1), '4232')
        contract = CsvContract(COLUMNS, {'LMHub_Received': '1'}, '%Y-%m-%d %H:%M:%S', TZ)
        self.assertEqual(parse_delivery_csv(content, contract, CreateWindow(START, START+1), '4232')[0]['create_time'], START)

    def test_html_json_binary_bad_unicode_malformed_missing_and_duplicate_headers(self):
        samples = [b'<html>login</html>', b'{"error":0}', b'PK\x03\x04binary', b'\xff', b'a,a\n1,2', b'only\n1', csv_bytes()+b'extra,width\n']
        for content in samples:
            with self.subTest(content=content[:20]), self.assertRaises(ExportIncomplete):
                parse_delivery_csv(content, CONTRACT, CreateWindow(START, START+1), '4232')

    def test_missing_assignment_evidence_and_unapproved_pii_mapping_rejected(self):
        for columns in [{k:v for k,v in COLUMNS.items() if v != 'driver_id'}, {**COLUMNS, 'Address': 'buyer_address'}]:
            with self.assertRaises(ValueError): CsvContract(columns, {'LMHub_Received':'1'}).validate()

    def test_at_cap_splits_even_when_count_says_exactly_cap(self):
        calls=[]
        def fetch(window):
            calls.append(window)
            if window.stop-window.start==2:
                return ExportSlice([order(str(i), START+i%2) for i in range(10000)], 10000, 7)
            return ExportSlice([order(str(i), window.start) for i in range(window.start-START,10000,2)],5000,8+window.start-START)
        rows, stats = collect_delivery_exports(CreateWindow(START, START+2), fetch, expected_unique=10000, initial_parts=1)
        self.assertEqual(len(rows), 10000);self.assertEqual(len(calls),3);self.assertTrue(stats['source_complete'])

    def test_same_timestamp_cap_never_claims_complete(self):
        with self.assertRaises(ExportIncomplete):
            collect_delivery_exports(CreateWindow(START, START+1), lambda w: ExportSlice([order(str(i)) for i in range(10000)],10000,7))

    def test_truncated_below_cap_splits_and_checks_unique_union(self):
        def fetch(window):
            if window.stop-window.start>1:return ExportSlice([order()],2,7,truncated=True)
            return ExportSlice([order(str(window.start),window.start)],1,8)
        rows,stats=collect_delivery_exports(CreateWindow(START,START+2),fetch,expected_unique=2)
        self.assertEqual(len(rows),2);self.assertEqual(len(stats['leaf_windows']),2)

    def test_identical_duplicate_shipment_is_deduplicated_but_conflicting_row_fails(self):
        rows,_=collect_delivery_exports(CreateWindow(START,START+1),lambda w:ExportSlice([order(),order()],1,7))
        self.assertEqual(len(rows),1)
        with self.assertRaises(ExportIncomplete):collect_delivery_exports(CreateWindow(START,START+1),lambda w:ExportSlice([order(),{**order(),'driver_id':'9'}],1,7))

    def test_unknown_count_bad_count_global_mismatch_budget_cancel_fail_closed(self):
        for kwargs,result in [({},ExportSlice([order()],None,7)),({},ExportSlice([order()],0,7)),({'expected_unique':2},ExportSlice([order()],1,7)),({'max_tasks':0},ExportSlice([],0,7)),({'max_rows':0},ExportSlice([order()],1,7)),({'cancelled':lambda:True},ExportSlice([],0,7))]:
            with self.assertRaises(ExportIncomplete):collect_delivery_exports(CreateWindow(START,START+1),lambda w:result,**kwargs)

    def test_complete_empty_requires_zero_independent_count(self):
        rows,stats=collect_delivery_exports(CreateWindow(START,START+1),lambda w:ExportSlice([],0,7),expected_unique=0)
        self.assertEqual(rows,[]);self.assertTrue(stats['source_complete'])

    def test_task_matching_ignores_metadata_times_and_rejects_wrong_scope(self):
        def check(value):return require_task_scope(value,task_id=7,station_id='4232',condition=CONDITION)
        self.assertEqual(check(task())['ctime'],10)
        for changes in [{'task_id':8},{'station_id':9999},{'biz_name':'pickup'},{'export_name':'other'},{'condition':'{"cut":'},{'condition':json.dumps({**CONDITION,'create_time':'0,1'})},{'export_status':99},{'export_status':True}]:
            with self.assertRaises(ExportIncomplete):check(task(**changes))

    def test_task_journal_reuses_exact_id_and_leaves_uncertain_create_for_recovery(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'export.sqlite';journal=ExportTaskJournal(path);scope=export_scope('4232',CONDITION)
            created=Mock(return_value=7)
            self.assertEqual(journal.acquire('job',scope,created),7);journal.close()
            journal=ExportTaskJournal(path);self.assertEqual(journal.acquire('job',scope,created),7);self.assertEqual(created.call_count,1)
            def broken():raise TimeoutError('uncertain response')
            with self.assertRaises(ExportIncomplete):journal.acquire('job2',scope,broken)
            with self.assertRaises(ExportIncomplete):journal.acquire('job2',scope,created)
            with self.assertRaises(ExportIncomplete):journal.recover('job2',scope,[task(station_id=9999)])
            with self.assertRaises(ExportIncomplete):journal.recover('job2',scope,[task(),task(identity=8)])
            with self.assertRaises(ExportIncomplete):journal.recover('job2',scope,[task(ctime=10)])
            journal.recover('job2',scope,[task(ctime=int(time.time()))]);self.assertEqual(journal.acquire('job2',scope,created),7);journal.close()
            self.assertNotIn(b'https://',path.read_bytes())

    def test_bounded_list_scan_rejects_repeats_and_stuck_cursor(self):
        pages={None:([task()], 'next'),'next':([task(identity=8)], None)}
        self.assertEqual(len(bounded_task_scan(lambda cursor,count:pages[cursor])),2)
        for fetch in [lambda c,n:([task()],'same'),lambda c,n:([{}],None)]:
            with self.assertRaises(ExportIncomplete):bounded_task_scan(fetch,max_pages=2)

    def test_csv_roundtrip_preserves_existing_backlog_mapping_assignment_received_day_and_wh_cot(self):
        from sdd_data.delivery_inventory import build_inventory
        from tests.test_delivery_inventory import MAPPING, AREAS
        content=csv_bytes(**{'Tạo lúc':str(START),'Nhận lúc':str(START+13*3600),'Phường':'Phường A'})
        parsed=parse_delivery_csv(content,CONTRACT,CreateWindow(START,START+1),'4232')
        actual,stats=build_inventory(parsed,MAPPING,AREAS)
        self.assertEqual(stats['included'],1);self.assertEqual(actual[0]['area'],'KV1')
        self.assertEqual(actual[0]['ward'],'Phường A')
        self.assertEqual(actual[0]['report_date'],'2026-12-01');self.assertEqual(actual[0]['order_type'],'WH')
        self.assertEqual(actual[0]['cot_group'],'2026-12-01 COT 2')
        assigned=parse_delivery_csv(csv_bytes(**{'Tên tài xế':'assigned'}),CONTRACT,CreateWindow(START,START+1),'4232')
        self.assertEqual(build_inventory(assigned,MAPPING,AREAS)[0],[])

    def test_poll_queued_running_success_fail_timeout_and_exact_scope(self):
        client=object.__new__(SpxExportClient);client.task=Mock(side_effect=[task(state=0),task(state=1),task(state=2)])
        clock=[0]
        def sleep(seconds):clock[0]+=seconds
        result=client.wait_for_task(7,station_id='4232',condition=CONDITION,sleep=sleep,monotonic=lambda:clock[0])
        self.assertEqual(result['export_status'],2);self.assertEqual(client.task.call_count,3)
        for state in [3,11,99]:
            client.task=Mock(return_value=task(state=state))
            with self.assertRaises(ExportIncomplete):client.wait_for_task(7,station_id='4232',condition=CONDITION,sleep=sleep,monotonic=lambda:clock[0])
        client.task=Mock(return_value=task(state=0));clock[0]=0
        with self.assertRaises(ExportIncomplete):client.wait_for_task(7,station_id='4232',condition=CONDITION,timeout=3,sleep=sleep,monotonic=lambda:clock[0])

    def test_expired_signed_url_refreshes_same_task_without_auth_cookies(self):
        client=object.__new__(SpxExportClient)
        client._get_export_data=Mock(side_effect=[{'download_url':'https://storage.test/first?secret=1','expire_in_sec':600},{'download_url':'https://storage.test/second?secret=2','expire_in_sec':600}])
        expired=Mock();expired.status_code=403;expired.__enter__=Mock(return_value=expired);expired.__exit__=Mock(return_value=False)
        good=Mock();good.status_code=200;good.headers={'Content-Type':'text/csv; charset=utf-8'};good.iter_content.return_value=[csv_bytes()];good.__enter__=Mock(return_value=good);good.__exit__=Mock(return_value=False)
        session=Mock();session.get.side_effect=[expired,good]
        self.assertEqual(client.download_csv(7,allowed_hosts={'storage.test'},anonymous_session=session),csv_bytes())
        self.assertEqual(client._get_export_data.call_count,2)
        self.assertTrue(all(call.args[1]['task_id']==7 for call in client._get_export_data.call_args_list))
        self.assertNotIn('cookies',session.get.call_args.kwargs);self.assertFalse(session.get.call_args.kwargs['allow_redirects'])

    def test_download_rejects_host_and_html_and_sanitizes_transport_url(self):
        client=object.__new__(SpxExportClient);client._get_export_data=Mock(return_value={'download_url':'https://evil.test/a','expire_in_sec':600})
        with self.assertRaises(ExportIncomplete):client.download_csv(7,allowed_hosts={'storage.test'})
        client._get_export_data=Mock(return_value={'download_url':'https://storage.test/a?secret=hidden','expire_in_sec':600})
        session=Mock();session.get.side_effect=__import__('requests').ConnectionError('https://storage.test/a?secret=hidden')
        with self.assertRaises(ExportIncomplete) as error:client.download_csv(7,allowed_hosts={'storage.test'},anonymous_session=session)
        self.assertNotIn('hidden',str(error.exception))


if __name__=='__main__':unittest.main()
