import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from sdd_data.delivery_export import CreateWindow, ExportIncomplete, ExportSlice, collect_delivery_exports
from sdd_data.delivery_export_files import DeliveryAMHubFileClient, canonical_received_snapshot, read_delivery_file
from sdd_data.delivery_export_metrics import ExportMetrics
from sdd_data.spx_export import ExportTaskJournal, SpxExportClient
from sdd_data.transform import TZ
from datetime import datetime
from tests.test_delivery_export_files import csv_file, record, zipped


class IncidentTests(unittest.TestCase):
    def test_resume_uses_verified_file_without_network_and_rejects_tampering(self):
        client=Mock(spec=['session','wait_for_task','download_export'])
        client.session.return_value=object()
        client.wait_for_task.return_value={'export_status':2}
        client.download_export.return_value=csv_file()
        response=Mock(status_code=200)
        response.json.return_value={'retcode':0,'data':{'task_id':123}}
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)
            journal=ExportTaskJournal(path/'tasks.sqlite')
            adapter=DeliveryAMHubFileClient(client,station_id=4232,condition_template={'task_type':'export_amhub_forward_order','operation_station_id':4232},folder=path)
            window=CreateWindow(1,100)
            try:
                with patch('sdd_data.delivery_export_files.requests.Session.request',return_value=response) as create:
                    adapter.fetch(window,journal=journal,job_id='job')
                    client.wait_for_task.side_effect=AssertionError('resume must stay offline')
                    adapter.fetch(window,journal=journal,job_id='job')
                self.assertEqual(create.call_count,1)
                self.assertEqual(client.download_export.call_count,1)
                receipt=path/'task-123.receipt.json';saved=receipt.read_text()
                for key,value in [('task_id',124),('station_id','9'),('export_status',1),('condition_sha256','f'*64),('window',[0,100]),('sha256','f'*64),('parts',[])]:
                    receipt.write_text(json.dumps({**json.loads(saved),key:value}))
                    with self.subTest(key=key),self.assertRaises(ExportIncomplete):adapter.fetch(window,journal=journal,job_id='job')
                receipt.write_text(saved)
                (path/'task-123.download').write_bytes(csv_file([record('OTHER')]))
                with self.assertRaises(ExportIncomplete):adapter.fetch(window,journal=journal,job_id='job')
            finally:journal.close()

    def test_multipart_physical_cap_and_ten_local_windows(self):
        stamp=int(datetime(2026,12,11,9,tzinfo=TZ).timestamp());window=CreateWindow(stamp,stamp+100)
        rows=[record(str(i)) for i in range(12000)]
        file=read_delivery_file(zipped([('a.csv',csv_file(rows[:6000])),('b.csv',csv_file(rows[6000:]))]))
        receipt={'task_id':1,'station_id':4232,'window':[window.start,window.stop],'sha256':file.sha256,'export_status':2}
        canonical,_=canonical_received_snapshot(file,receipt,window=window,station_id=4232,station_name='Synthetic Hub')
        def local(part):
            selected=[r for r in canonical if part.start<=r['received_time']<part.stop]
            return ExportSlice(selected,len(selected),1)
        actual,stats=collect_delivery_exports(window,local,time_field='received_time',row_cap=None,expected_unique=len(canonical))
        self.assertEqual(len(actual),12000);self.assertEqual(stats['fetch_calls'],10)
        file.parts[1]['records']=10000
        with self.assertRaises(ExportIncomplete):canonical_received_snapshot(file,receipt,window=window,station_id=4232,station_name='Synthetic Hub')

    def test_strict_eof_and_received_station_status_weight_fail_closed(self):
        stamp=int(datetime(2026,12,11,9,tzinfo=TZ).timestamp());window=CreateWindow(stamp,stamp+1)
        for index,value in [(1,'2026-12-11 09:00:01'),(2,'Delivered'),(3,'Other Hub'),(9,'1,25'),(9,'-1')]:
            source=record();source[index]=value;file=read_delivery_file(csv_file([source]))
            receipt={'task_id':1,'station_id':4232,'window':[stamp,stamp+1],'sha256':file.sha256,'export_status':2}
            with self.subTest(index=index,value=value),self.assertRaises(ExportIncomplete):canonical_received_snapshot(file,receipt,window=window,station_id=4232,station_name='Synthetic Hub')
        with self.assertRaises(ExportIncomplete):read_delivery_file(csv_file()+b'"unterminated')

    def test_poll_metrics_separate_http_sleep_and_server_combined_lifecycle(self):
        now=[0.0];condition={'scope':'synthetic'}
        task={'task_id':123,'station_id':4232,'biz_name':'fleet_order','export_name':'export_forward_order','condition':condition,'ctime':10,'mtime':14}
        client=object.__new__(SpxExportClient)
        client.task=Mock(side_effect=[{**task,'export_status':0},{**task,'export_status':2}])
        with tempfile.TemporaryDirectory() as directory:
            metrics=ExportMetrics(directory)
            result=client.wait_for_task(123,station_id=4232,condition=condition,metrics=metrics,monotonic=lambda:now[0],sleep=lambda s:now.__setitem__(0,now[0]+s))
            self.assertEqual(result['export_status'],2)
            self.assertEqual(metrics.counts['poll_http'],2)
            self.assertEqual(metrics.totals['poll_sleep'],1)
            self.assertEqual(metrics.totals['server_queue_and_export'],4)
