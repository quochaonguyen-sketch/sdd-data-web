from dataclasses import replace
import csv
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from sdd_data.delivery_export import (CreateWindow, ExportIncomplete, ExportSlice, initial_create_windows,
    collect_delivery_exports, task_condition_fingerprint)
from sdd_data.delivery_export_checkpoint import ExportWindowCheckpoint
from sdd_data.delivery_export_source import (CreateTimeBoundaryContract, DeliveryExportOptions, ExportQualification,
    ExportCsvBatch, csv_contract_digest, select_inventory_reader, read_export_inventory)
from sdd_data.delivery_inventory import prepare_inventory
from sdd_data.spx_export import export_scope
from tests.test_delivery_export import START, CONTRACT, COLUMNS, order
from tests.test_delivery_inventory import MAPPING, settings

SCOPE = task_condition_fingerprint({'fixture':'not a real production qualification'})


class FixtureAdapter:
    """Only synthetic, no HTTP; proof digests below identify fixture contracts."""
    session_scope='synthetic-account-only'
    backlog_filters={'order_status':'1','current_station_ids':'4232'}
    csv_contract=CONTRACT
    boundary_contract=CreateTimeBoundaryContract('fixture_order_time',True,'Asia/Ho_Chi_Minh',SCOPE,True)

    def __init__(self,window,count=20):
        self.records=[];self.calls=[];self.creates=0
        for i in range(count):
            created=window.start+i*(window.stop-window.start)//count
            self.records.append({'shipment_id':f'SYNTH-{i:06d}','create_time':created,
                'current_station_received_time':created+3600,'order_status':'1','current_station_id':'4232',
                'driver_id':'','driver_name':'','pickup_station_name':'Synthetic Warehouse',
                'zone_id':'route-a','receiver_ward_name':'Phường A'})

    def condition(self,window):
        return {**self.boundary_contract.encode(window),**self.backlog_filters}

    def count_unique(self,window):
        return len([r for r in self.records if window.start <= r['create_time'] < window.stop])

    def fetch_csv(self,window,*,journal,job_id):
        self.calls.append(window)
        records=[r for r in self.records if window.start <= r['create_time'] < window.stop]
        condition=self.condition(window)
        def create():
            self.creates+=1
            return self.creates
        task_id=journal.acquire(job_id,export_scope('4232',condition),create)
        out=io.StringIO(newline='');writer=csv.DictWriter(out,fieldnames=list(COLUMNS));writer.writeheader()
        for record in records[:10000]:
            writer.writerow({h:'LMHub_Received' if field=='order_status' else record[field] for h,field in COLUMNS.items()})
        task={'task_id':task_id,'station_id':4232,'biz_name':'fleet_order','export_name':'export_forward_order',
              'condition':json.dumps(condition),'export_status':2}
        return ExportCsvBatch(out.getvalue().encode('utf-8-sig'),task,len(records),len(records)>10000)

    def reconcile_union(self,window,rows):
        expected={r['shipment_id']:r for r in self.records if window.start <= r['create_time'] < window.stop}
        return expected == {r['shipment_id']:r for r in rows}


def options(window,adapter,job='synthetic-job'):
    proof=ExportQualification(adapter.session_scope,SCOPE,SCOPE,csv_contract_digest(adapter.csv_contract),SCOPE,True)
    return DeliveryExportOptions(True,job,window,adapter,proof)


class TenWindowTests(unittest.TestCase):
    def test_default_ten_intervals_cover_uneven_duration_without_overlap_or_gap(self):
        whole=CreateWindow(START,START+103)
        parts=initial_create_windows(whole)
        self.assertEqual(len(parts),10);self.assertEqual(parts[0].start,whole.start);self.assertEqual(parts[-1].stop,whole.stop)
        self.assertTrue(all(a.stop==b.start for a,b in zip(parts,parts[1:])))
        self.assertEqual([second for p in parts for second in range(p.start,p.stop)],list(range(whole.start,whole.stop)))
        self.assertLessEqual(max(p.stop-p.start for p in parts)-min(p.stop-p.start for p in parts),1)

    def test_short_ranges_use_fewer_nonempty_time_windows_and_reject_bad_counts(self):
        for seconds in [1,3,9,10]:
            parts=initial_create_windows(CreateWindow(START,START+seconds))
            self.assertEqual(len(parts),seconds);self.assertTrue(all(p.stop-p.start==1 for p in parts))
        for count in [0,129,True,1.5]:
            with self.assertRaises(ValueError):initial_create_windows(CreateWindow(START,START+100),count)

    def test_empty_order_intervals_are_qualified_and_processed_sequentially(self):
        seen=[]
        def fetch(window):
            seen.append(window)
            rows=[order(created=window.start)] if window.start==START else []
            return ExportSlice(rows,len(rows),len(seen))
        rows,stats=collect_delivery_exports(CreateWindow(START,START+100),fetch,expected_unique=1)
        self.assertEqual(len(rows),1);self.assertEqual(stats['initial_windows'],10)
        self.assertEqual(stats['fetch_calls'],10);self.assertEqual(len(stats['leaf_windows']),10)
        self.assertEqual([w.start for w in seen],list(range(START,START+100,10)))

    def test_skewed_initial_interval_splits_further_instead_of_assuming_2000_per_file(self):
        data=[order(str(i),START+i//3000) for i in range(15000)]
        data += [order(str(i),START+99) for i in range(15000,20000)]
        calls=[]
        def fetch(window):
            matched=[r for r in data if window.start<=r['create_time']<window.stop];calls.append(window)
            return ExportSlice(matched[:10000],len(matched),len(calls),len(matched)>10000)
        rows,stats=collect_delivery_exports(CreateWindow(START,START+100),fetch,expected_unique=20000)
        self.assertEqual(len(rows),20000);self.assertGreater(stats['fetch_calls'],10)
        self.assertTrue(all(w['csv_rows']<10000 for w in stats['leaf_windows']))

    def test_one_second_with_exact_cap_still_fails_with_ten_initial_parts(self):
        def fetch(window):
            rows=[order(str(i),START) for i in range(10000)] if window.start==START else []
            return ExportSlice(rows,len(rows),7)
        with self.assertRaisesRegex(ExportIncomplete,'One create_time second'):
            collect_delivery_exports(CreateWindow(START,START+100),fetch)

    def test_resume_keeps_three_completed_windows_and_fetches_only_seven_remaining(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'windows.sqlite';cache=ExportWindowCheckpoint(path,job_id='job',scope=SCOPE)
            seen=[]
            def first(window):
                if len(seen)==3:raise TimeoutError('synthetic interruption')
                seen.append(window);return ExportSlice([order(str(window.start),window.start)],1,len(seen))
            with self.assertRaises(TimeoutError):collect_delivery_exports(CreateWindow(START,START+100),first,checkpoint=cache)
            cache.close();cache=ExportWindowCheckpoint(path,job_id='job',scope=SCOPE);retried=[]
            def resume(window):
                retried.append(window);return ExportSlice([order(str(window.start),window.start)],1,len(retried)+3)
            rows,stats=collect_delivery_exports(CreateWindow(START,START+100),resume,checkpoint=cache,expected_unique=10)
            self.assertEqual(len(rows),10);self.assertEqual(stats['resumed_windows'],3);self.assertEqual(stats['fetch_calls'],7)
            self.assertFalse(set(seen)&set(retried));cache.close()

    def test_capped_parent_checkpoint_is_reused_without_recreating_its_task(self):
        whole=CreateWindow(START,START+2)
        with tempfile.TemporaryDirectory() as folder:
            cache=ExportWindowCheckpoint(Path(folder)/'checkpoint.sqlite',job_id='job',scope=SCOPE)
            parent=ExportSlice([order(str(i),START+i%2) for i in range(10000)],10000,7)
            def first(window):
                if window==whole:return parent
                raise TimeoutError('interrupted before child result')
            with self.assertRaises(TimeoutError):collect_delivery_exports(whole,first,checkpoint=cache,initial_parts=1)
            calls=[]
            def resume(window):
                self.assertNotEqual(window,whole);calls.append(window)
                return ExportSlice([order(str(i),window.start) for i in range(window.start-START,10000,2)],5000,len(calls)+7)
            rows,stats=collect_delivery_exports(whole,resume,checkpoint=cache,initial_parts=1,expected_unique=10000)
            self.assertEqual(len(rows),10000);self.assertEqual(stats['resumed_windows'],1);self.assertEqual(stats['fetch_calls'],2);cache.close()

    def test_checkpoint_rejects_changed_plan_corruption_private_fields_and_byte_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'checkpoint.sqlite';cache=ExportWindowCheckpoint(path,job_id='job',scope=SCOPE)
            window=CreateWindow(START,START+1);result=ExportSlice([order()],1,7)
            cache.put(window,result)
            with self.assertRaises(ExportIncomplete):ExportWindowCheckpoint(path,job_id='job',scope='f'*64)
            with self.assertRaises(ExportIncomplete):cache.put(CreateWindow(START+1,START+2),ExportSlice([{**order(),'cookie':'forbidden'}],1,8))
            with cache.db:cache.db.execute('UPDATE slices SET payload=?',('{}',))
            with self.assertRaisesRegex(ExportIncomplete,'checksum'):cache.get(window)
            cache.close();small=ExportWindowCheckpoint(Path(folder)/'small.sqlite',job_id='job',scope=SCOPE,max_bytes=10)
            with self.assertRaises(ExportIncomplete):small.put(window,result)
            small.close()

    def test_boundary_and_timezone_translation_require_explicit_verified_contract(self):
        window=CreateWindow(START,START+3)
        inclusive=CreateTimeBoundaryContract('fixture',True,'Asia/Ho_Chi_Minh',SCOPE,True)
        self.assertEqual(inclusive.encode(window),{'fixture':f'{START},{START+2}'})
        self.assertEqual(replace(inclusive,inclusive_end=False).encode(window),{'fixture':f'{START},{START+3}'})
        self.assertEqual(replace(inclusive,inclusive_start=False).encode(window),{'fixture':f'{START-1},{START+2}'})
        for bad in [replace(inclusive,verified=False),replace(inclusive,timezone='UTC'),replace(inclusive,evidence_sha256='')]:
            with self.assertRaises(ExportIncomplete):bad.encode(window)

    def test_selection_defaults_off_and_missing_qualification_fails_before_any_google_or_tracking(self):
        self.assertEqual(select_inventory_reader(station_id='4232'),'tracking')
        self.assertEqual(select_inventory_reader(DeliveryExportOptions(),station_id='4232'),'tracking')
        with tempfile.TemporaryDirectory() as folder, patch('sdd_data.delivery_inventory.load_coverage') as coverage, patch('sdd_data.delivery_inventory.load_seller_wards') as wards, patch('sdd_data.delivery_inventory.InventoryClient') as legacy:
            with self.assertRaises(ExportIncomplete):prepare_inventory(settings(Path(folder)),root=Path(folder),export_options=DeliveryExportOptions(enabled=True))
            coverage.assert_not_called();wards.assert_not_called();legacy.assert_not_called()

    def test_session_filter_schema_and_natural_proof_are_mandatory(self):
        window=CreateWindow(START,START+100);adapter=FixtureAdapter(window);opts=options(window,adapter)
        for bad in [replace(opts,qualification=replace(opts.qualification,qualified=False)),
                    replace(opts,qualification=replace(opts.qualification,session_scope='other')),
                    replace(opts,qualification=replace(opts.qualification,csv_schema_sha256='f'*64)),
                    replace(opts,qualification=replace(opts.qualification,natural_reconciliation_sha256=''))]:
            with self.assertRaises(ExportIncomplete):select_inventory_reader(bad,station_id='4232')
        with self.assertRaises(ExportIncomplete):select_inventory_reader(opts,station_id='9999')

    def test_qualified_fixture_reader_ten_parts_then_resume_without_any_new_tasks(self):
        window=CreateWindow(START,START+100);adapter=FixtureAdapter(window);opts=options(window,adapter)
        with tempfile.TemporaryDirectory() as folder:
            rows,stats=read_export_inventory(settings(Path(folder)),root=Path(folder),options=opts)
            self.assertEqual(len(rows),20);self.assertEqual(stats['initial_windows'],10);self.assertEqual(adapter.creates,10)
            adapter.fetch_csv=Mock(side_effect=AssertionError('must reuse completed windows'))
            replay,replayed=read_export_inventory(settings(Path(folder)),root=Path(folder),options=opts)
            self.assertEqual(replay,rows);self.assertEqual(replayed['resumed_windows'],10);self.assertEqual(replayed['fetch_calls'],0)
            self.assertEqual(replayed['export_concurrency'],1)

    def test_full_prepare_uses_existing_transform_and_does_not_fall_back_to_tracking(self):
        window=CreateWindow(START-14*86400,START-1);adapter=FixtureAdapter(window);opts=options(window,adapter)
        with tempfile.TemporaryDirectory() as folder, patch('sdd_data.delivery_inventory.load_coverage',return_value=MAPPING), patch('sdd_data.delivery_inventory.load_seller_wards',return_value={}), patch('sdd_data.delivery_inventory.InventoryClient') as legacy:
            rows,stats=prepare_inventory(settings(Path(folder)),root=Path(folder),export_options=opts)
            self.assertEqual(len(rows),20);self.assertTrue(stats['source_complete']);self.assertEqual(stats['fetch']['initial_windows'],10)
            self.assertTrue(all(row['status']=='LMHub_Received' and row['area']=='KV1' for row in rows));legacy.assert_not_called()

    def test_qualified_empty_snapshot_and_empty_window_checkpoints_resume_completely(self):
        window=CreateWindow(START,START+100);adapter=FixtureAdapter(window,count=0);opts=options(window,adapter)
        with tempfile.TemporaryDirectory() as folder:
            rows,stats=read_export_inventory(settings(Path(folder)),root=Path(folder),options=opts)
            self.assertEqual(rows,[]);self.assertTrue(stats['source_complete']);self.assertEqual(adapter.creates,10)
            adapter.fetch_csv=Mock(side_effect=AssertionError('empty completed windows must also resume'))
            rows,replayed=read_export_inventory(settings(Path(folder)),root=Path(folder),options=opts)
            self.assertEqual(rows,[]);self.assertEqual(replayed['resumed_windows'],10);self.assertEqual(replayed['fetch_calls'],0)

    def test_incorrect_lookback_window_blocks_before_mapping_io(self):
        window=CreateWindow(START,START+100);adapter=FixtureAdapter(window)
        with tempfile.TemporaryDirectory() as folder, patch('sdd_data.delivery_inventory.load_coverage') as coverage:
            with self.assertRaisesRegex(ExportIncomplete,'lookback'):
                prepare_inventory(settings(Path(folder)),root=Path(folder),export_options=options(window,adapter))
            coverage.assert_not_called()

    def test_same_count_but_different_natural_union_does_not_claim_complete(self):
        window=CreateWindow(START,START+100);adapter=FixtureAdapter(window);adapter.reconcile_union=Mock(return_value=False)
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ExportIncomplete,'does not reconcile'):
                read_export_inventory(settings(Path(folder)),root=Path(folder),options=options(window,adapter))

    def test_order_count_changes_and_cancelled_collection_fail_closed(self):
        window=CreateWindow(START,START+100);adapter=FixtureAdapter(window);adapter.count_unique=Mock(side_effect=[20,21])
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ExportIncomplete):read_export_inventory(settings(Path(folder)),root=Path(folder),options=options(window,adapter))
            cancelled=threading.Event();cancelled.set()
            with self.assertRaises(ExportIncomplete):read_export_inventory(settings(Path(folder)),root=Path(folder),options=options(window,FixtureAdapter(window),job='job2'),stop_event=cancelled)


if __name__=='__main__':unittest.main()
