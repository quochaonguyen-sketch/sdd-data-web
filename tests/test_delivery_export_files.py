"""Synthetic only: no session, task creation, tracking or publication."""
import csv
from datetime import datetime,timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch
import zipfile
from xml.sax.saxutils import escape

from sdd_data.delivery_export import CreateWindow,ExportIncomplete,ExportSlice,collect_delivery_exports
from sdd_data.delivery_export_files import (read_delivery_file,reuse_snapshot_created,
    normalize_delivery_rows,created_timestamp,DeliveryAMHubFileClient,CREATE_ENDPOINT,weight_kg,
    DeliveryExportTaskJournal,ExportCreateRejected,ExportCreateCooldown)
from sdd_data.delivery_inventory import build_inventory,compact_inventory_payload
from tests.test_delivery_inventory import MAPPING,AREAS
from sdd_data.transform import TZ
from sdd_data.spx_export import ExportTaskJournal
from sdd_data.spx_export import export_scope

START=1796900000
HEAD=['Order ID','Received Time','Status','Current Station','Driver ID','Driver Name','Pickup Station','Zone ID','Ward Name','Input Weight(Kg)','Buyer Phone']

def record(identity='SYNTH-00001'):
    return [identity,'2026-12-11 09:00:00','LMHub_Received','Synthetic Hub','','','Kho tổng hợp','route-a','Phường A','1.250','SYNTH-PRIVATE-OMITTED']

def csv_file(rows=None,head=None):
    output=io.StringIO(newline='');writer=csv.writer(output);writer.writerow(head or HEAD)
    writer.writerows([record()] if rows is None else rows)
    return output.getvalue().encode('utf-8-sig')

def zipped(files):
    output=io.BytesIO()
    with zipfile.ZipFile(output,'w',zipfile.ZIP_DEFLATED) as archive:
        for name,data in files:archive.writestr(name,data)
    return output.getvalue()

def xlsx_file(rows):
    matrix=[HEAD]+rows;xml=[]
    for index,row in enumerate(matrix,1):
        cells=''.join(f'<c r="{chr(65+i)}{index}" t="inlineStr"><is><t>{escape(value)}</t></is></c>' for i,value in enumerate(row))
        xml.append(f'<row r="{index}">{cells}</row>')
    sheet='<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'+''.join(xml)+'</sheetData></worksheet>'
    return zipped([('xl/workbook.xml',b'<workbook/>'),('xl/worksheets/sheet1.xml',sheet.encode())])

class FileTests(unittest.TestCase):
    def test_csv_unicode_identity_and_sensitive_columns_discarded(self):
        file=read_delivery_file(csv_file())
        self.assertEqual(file.rows[0]['receiver_ward_name'],'Phường A')
        self.assertNotIn('SYNTH-PRIVATE',json.dumps(file.rows))
        self.assertEqual(file.summary()['unique'],1)
        self.assertFalse(file.summary()['has_create_time_column'])

    def test_all_parts_read_beyond_10000_not_assumed_task_cap(self):
        rows=[record(f'SYNTH-{i:05d}') for i in range(23669)]
        file=read_delivery_file(zipped([('part1.csv',csv_file(rows[:10000])),('part2.xlsx',xlsx_file(rows[10000:20000])),('part3.csv',csv_file(rows[20000:]))]))
        self.assertEqual(file.summary()['unique'],23669)
        self.assertEqual([p['records'] for p in file.parts],[10000,10000,3669])

    def test_zero_rows_is_valid_file_not_completeness_proof(self):
        self.assertEqual(read_delivery_file(csv_file([])).rows,[])

    def test_html_json_bad_utf8_and_width_rejected(self):
        for content in [b'<html>login</html>',b'{"error":1}',b'\xff',csv_file([record()+['extra']]),csv_file([record()[:-1]])]:
            with self.subTest(content=content[:12]),self.assertRaises(ExportIncomplete):read_delivery_file(content)

    def test_required_schema_and_alias_collision_rejected(self):
        for head,rows in [(HEAD[:-2],[record()[:-2]]),(HEAD+['Create Time','Created Time'],[record()+['x','y']]),(HEAD+[HEAD[-1]],[record()+['x']])]:
            with self.assertRaises(ExportIncomplete):read_delivery_file(csv_file(rows,head))

    def test_parts_schema_mismatch_is_not_silently_merged(self):
        with self.assertRaises(ExportIncomplete):read_delivery_file(zipped([('a.csv',csv_file()),('b.csv',csv_file([record()+['x']],HEAD+['Other']))]))

    def test_archive_budgets_and_unknown_members_fail_closed(self):
        for content,kwargs in [(zipped([('../a.csv',csv_file())]),{}),(zipped([('manifest.json',b'{}')]),{}),(zipped([('a.csv',csv_file())]),{'max_expanded_bytes':1}),(csv_file(),{'max_records':0})]:
            with self.assertRaises(ExportIncomplete):read_delivery_file(content,**kwargs)

    def test_xlsx_formula_and_entity_rejected(self):
        for sheet in [b'<worksheet><f>1+1</f></worksheet>',b'<!DOCTYPE foo [<!ENTITY x "v">]><worksheet/>']:
            content=zipped([('xl/workbook.xml',b'<workbook/>'),('xl/worksheets/sheet1.xml',sheet)])
            with self.assertRaises(ExportIncomplete):read_delivery_file(content)

    def test_snapshot_requires_complete_valid_nonconflicting_exact_ids(self):
        rows=read_delivery_file(csv_file()).rows;source=[{'shipment_id':rows[0]['shipment_id'],'create_time':datetime.fromtimestamp(START,timezone.utc).isoformat()}]
        restored,summary=reuse_snapshot_created(rows,source,station_id=4232,verified_snapshot_station='4232')
        self.assertTrue(summary['coverage_100_percent']);self.assertEqual(restored[0]['create_time'],START)
        for invalid in [[],[{**source[0],'create_time':None}],source+[{**source[0],'create_time':START+1}]]:
            restored,summary=reuse_snapshot_created(rows,invalid,station_id=4232,verified_snapshot_station=4232)
            self.assertIsNone(restored);self.assertFalse(summary['coverage_100_percent'])
        with self.assertRaises(ExportIncomplete):reuse_snapshot_created(rows,source,station_id=4232,verified_snapshot_station=1)

    def test_created_time_rejects_naive_taskish_invalid_or_fractional_values(self):
        for value in [None,'2026-12-10 20:13:20',True,1.25,0,'2105-01-01T00:00:00+00:00']:
            with self.subTest(value=value),self.assertRaises(ExportIncomplete):created_timestamp(value)

    def test_normalize_requires_timestamp_status_station_window_and_dedups(self):
        file=read_delivery_file(csv_file([record(),record()]));stamp=int(datetime(2026,12,11,9,tzinfo=TZ).timestamp());window=CreateWindow(stamp,stamp+1)
        args=dict(window=window,station_id=4232,station_name='Synthetic Hub')
        result=normalize_delivery_rows(file,**args)
        self.assertEqual(len(result),1);self.assertEqual(result[0]['order_status'],'1')
        self.assertIsNone(result[0]['create_time']);self.assertEqual(result[0]['input_weight_kg'],'1.250')
        for key,value in [('order_status','Delivering'),('current_station_name','Other'),('received_time','bad'),('input_weight_kg','1,250')]:
            old=file.rows[0][key];file.rows[0][key]=value
            with self.assertRaises(ExportIncomplete):normalize_delivery_rows(file,**args)
            file.rows[0][key]=old
        with self.assertRaises(ExportIncomplete):normalize_delivery_rows(file,**{**args,'window':CreateWindow(stamp-1,stamp)})

    def test_task_body_scope_checkpoint_exact_poll_and_resume_without_create(self):
        template={'task_type':'export_amhub_forward_order','operation_station_id':4232,'search_id_list':[],'tracking_status':'','ctime':''}
        client=Mock(spec=['session','wait_for_task','download_export']);client.session.return_value=object()
        client.wait_for_task.return_value={'export_status':2,'file_record_limit':0};client.download_export.return_value=csv_file()
        response=Mock(status_code=200);response.json.return_value={'retcode':0,'data':{'task_id':123}}
        window=CreateWindow(START,START+10)
        with tempfile.TemporaryDirectory() as directory:
            adapter=DeliveryAMHubFileClient(client,station_id=4232,condition_template=template,folder=directory)
            journal=ExportTaskJournal(Path(directory)/'journal.sqlite')
            try:
                with patch('sdd_data.delivery_export_files.requests.Session.request',return_value=response) as request:
                    first,receipt=adapter.fetch(window,journal=journal,job_id='fixture')
                    second,_=adapter.fetch(window,journal=journal,job_id='fixture')
                self.assertEqual(request.call_count,1);self.assertEqual(client.download_export.call_count,1)
                self.assertEqual(request.call_args.args[2],CREATE_ENDPOINT)
                self.assertEqual(request.call_args.kwargs['json'],{'tracking_status':'1','received_time':f'{START},{START+9}','current_station_ids':[4232]})
                self.assertEqual(client.wait_for_task.call_args.kwargs['condition']['search_id_list'],[])
                self.assertFalse(receipt['completeness_proven']);self.assertFalse(receipt['publication_performed'])
            finally:journal.close()

    def test_lost_create_response_never_retried_and_searched_template_rejected(self):
        template={'task_type':'export_amhub_forward_order','operation_station_id':4232}
        client=Mock(spec=['session']);client.session.return_value=object()
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ExportIncomplete):DeliveryAMHubFileClient(client,station_id=4232,condition_template={**template,'search_id_list':['id']},folder=directory)
            adapter=DeliveryAMHubFileClient(client,station_id=4232,condition_template=template,folder=directory);journal=ExportTaskJournal(Path(directory)/'journal.sqlite')
            try:
                with patch('sdd_data.delivery_export_files.requests.Session.request',side_effect=ValueError('fixture')) as request:
                    for _ in range(2):
                        with self.assertRaises(ExportIncomplete):adapter.fetch(CreateWindow(START,START+1),journal=journal,job_id='fixture')
                self.assertEqual(request.call_count,1)
            finally:journal.close()

    def test_received_basis_build_preserves_null_create_weight_and_cot(self):
        for hour,minute,kind,expected in [(11,59,'Warehouse','2026-12-11 COT 1'),(12,0,'Warehouse','2026-12-11 COT 2'),(12,29,'Shop','2026-12-11 COT 1'),(12,30,'Shop','2026-12-11 COT 2'),(23,0,'Shop','2026-12-12 COT 1')]:
            stamp=int(datetime(2026,12,11,hour,minute,tzinfo=TZ).timestamp())
            source={'shipment_id':'SYNTH','order_status':'1','zone_id':'route-a','received_time':stamp,'input_weight_kg':'2.750','pickup_station_name':kind,'current_station_received_time':stamp-86400,'create_time':None}
            rows,_=build_inventory([source],MAPPING,AREAS,export_received_time=True)
            self.assertIsNone(rows[0]['create_time']);self.assertEqual(rows[0]['input_weight_kg'],'2.750')
            self.assertEqual(rows[0]['report_date'],'2026-12-11');self.assertEqual(rows[0]['cot_group'],expected)
            with self.assertRaises(ValueError):build_inventory([source],MAPPING,AREAS)

    def test_weight_rejects_units_nonfinite_separators_negative(self):
        self.assertEqual(weight_kg('0.001'),'0.001')
        for value in ['',None,'-1','NaN','Infinity','1,25','1 kg','1e3']:
            with self.assertRaises(ExportIncomplete):weight_kg(value)

    def test_received_windows_ten_and_adaptive_exact_cap_fail_closed(self):
        whole=CreateWindow(START,START+100);data=[{'shipment_id':f'SYNTH-{i}','received_time':START+i//200,'input_weight_kg':'1.25','create_time':None} for i in range(20000)]
        def fetch(window):
            rows=[r for r in data if window.start<=r['received_time']<window.stop]
            return ExportSlice(rows,len(rows),window.start)
        rows,stats=collect_delivery_exports(whole,fetch,expected_unique=20000,time_field='received_time')
        self.assertEqual(len(rows),20000);self.assertEqual(stats['initial_windows'],10)
        self.assertEqual(stats['fetch_calls'],10)
        with self.assertRaises(ExportIncomplete):collect_delivery_exports(CreateWindow(START,START+1),lambda w:ExportSlice([{'shipment_id':str(i),'received_time':START} for i in range(10000)],10000,1),time_field='received_time')

    def test_definitive_rate_reject_cooldown_budget_and_uncertain_intent(self):
        now=[1000.0]
        with tempfile.TemporaryDirectory() as directory:
            journal=DeliveryExportTaskJournal(Path(directory)/'journal.sqlite',now=lambda:now[0],max_rejections=2)
            rejected=Mock(side_effect=ExportCreateRejected(75))
            try:
                with self.assertRaises(ExportCreateRejected):journal.acquire('job','scope',rejected)
                with self.assertRaises(ExportCreateCooldown) as pending:journal.acquire('job','scope',rejected)
                self.assertEqual(pending.exception.retry_after,76)
                self.assertEqual(rejected.call_count,1);now[0]+=76
                with self.assertRaises(ExportCreateRejected):journal.acquire('job','scope',rejected)
                now[0]+=76
                with self.assertRaises(ExportIncomplete):journal.acquire('job','scope',rejected)
                self.assertEqual(rejected.call_count,2)
                uncertain=Mock(side_effect=RuntimeError('lost response'))
                for _ in range(2):
                    with self.assertRaises(ExportIncomplete):journal.acquire('job','uncertain',uncertain)
                self.assertEqual(uncertain.call_count,1)
            finally:journal.close()

    def test_compact_weight_roundtrip_preserves_exact_decimal_and_null_created(self):
        stamp=int(datetime(2026,12,11,9,tzinfo=TZ).timestamp())
        rows,_=build_inventory([{'shipment_id':'SYNTH','order_status':'1','zone_id':'route-a','received_time':stamp,'input_weight_kg':'0.125'}],MAPPING,AREAS,export_received_time=True)
        compact=compact_inventory_payload({'p_rows':rows,'p_complete':True})
        wire=json.loads(json.dumps(compact,allow_nan=False));record=wire['p_records'][0]
        self.assertEqual(len(record),5);self.assertEqual(record[4],'0.125');self.assertIsNone(record[1])
        self.assertEqual(wire['p_groups'][record[3]][0],'2026-12-11')
        legacy=compact_inventory_payload({'p_rows':[{k:v for k,v in rows[0].items() if k!='input_weight_kg'}]})
        self.assertEqual(len(legacy['p_records'][0]),4)

    def test_reconcile_rejection_requires_exact_intent_and_known_rate_response(self):
        with tempfile.TemporaryDirectory() as directory:
            journal=DeliveryExportTaskJournal(Path(directory)/'journal.sqlite',now=lambda:1000)
            try:
                with self.assertRaises(ExportIncomplete):journal.acquire('job','scope',Mock(side_effect=RuntimeError('uncertain')))
                attempt=journal.task('job','scope')['intent_at']
                for args in [dict(http_status=403,error_code=90309999,is_login=False,attempt_at=attempt),dict(http_status=200,error_code=0,is_login=True,attempt_at=attempt),dict(http_status=403,error_code=90309999,is_login=True,attempt_at=attempt+100)]:
                    with self.assertRaises(ExportIncomplete):journal.reconcile_rate_rejection('job','scope',**args)
                journal.reconcile_rate_rejection('job','scope',http_status=403,error_code=90309999,is_login=True,attempt_at=attempt)
                self.assertEqual(journal.task('job','scope')['state'],'rate_rejected')
            finally:journal.close()

    def test_successful_task_creates_are_spaced_monotonically_and_resume_has_no_create(self):
        now=[100.0];creates=[];counter=[0]
        client=Mock(spec=['session','wait_for_task','download_export']);client.session.return_value=object()
        client.wait_for_task.return_value={'export_status':2};client.download_export.return_value=csv_file()
        def create(*args,**kwargs):
            counter[0]+=1;creates.append(now[0]);response=Mock(status_code=200);response.json.return_value={'retcode':0,'data':{'task_id':counter[0]}};return response
        with tempfile.TemporaryDirectory() as directory:
            journal=ExportTaskJournal(Path(directory)/'journal.sqlite')
            adapter=DeliveryAMHubFileClient(client,station_id=4232,condition_template={'task_type':'export_amhub_forward_order','operation_station_id':4232},folder=directory,min_create_interval=30)
            try:
                with patch('sdd_data.delivery_export_files.time.monotonic',side_effect=lambda:now[0]),patch('sdd_data.delivery_export_files.time.sleep',side_effect=lambda seconds:now.__setitem__(0,now[0]+seconds)),patch('sdd_data.delivery_export_files.requests.Session.request',side_effect=create):
                    adapter.fetch(CreateWindow(START,START+1),journal=journal,job_id='fixture')
                    adapter.fetch(CreateWindow(START+1,START+2),journal=journal,job_id='fixture')
                    adapter.fetch(CreateWindow(START,START+1),journal=journal,job_id='fixture')
                self.assertEqual(creates,[100.0,130.0]);self.assertEqual(counter[0],2)
            finally:journal.close()

    def test_lost_create_recovery_matches_request_scope_and_expanded_server_condition(self):
        body={'tracking_status':'1','received_time':'100,200','current_station_ids':[4232]};scope=export_scope(4232,body)
        condition={**body,'ctime':'','header':'synthetic-only','operation_station_id':4232,'task_type':'export_amhub_forward_order'}
        with tempfile.TemporaryDirectory() as directory:
            journal=DeliveryExportTaskJournal(Path(directory)/'journal.sqlite')
            try:
                with self.assertRaises(ExportIncomplete):journal.acquire('job',scope,Mock(side_effect=RuntimeError('lost response')))
                task={'task_id':123,'station_id':4232,'biz_name':'fleet_order','export_name':'export_forward_order','export_status':2,'ctime':journal.task('job',scope)['intent_at'],'condition':condition}
                for candidates in [[],[task,task],[{**task,'station_id':1}],[{**task,'ctime':task['ctime']-1}],[{**task,'condition':{**condition,'tracking_status':'2'}}]]:
                    with self.assertRaises(ExportIncomplete):journal.recover_filtered_task('job',scope,candidates,station_id=4232,request_body=body,expected_condition=condition)
                journal.recover_filtered_task('job',scope,[task],station_id=4232,request_body=body,expected_condition=condition)
                create=Mock();self.assertEqual(journal.acquire('job',scope,create),123);create.assert_not_called()
            finally:journal.close()
