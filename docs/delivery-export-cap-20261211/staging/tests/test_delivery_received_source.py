import json
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch

from sdd_data.delivery_export import CreateWindow,ExportIncomplete,task_condition_fingerprint
from sdd_data.delivery_export_files import canonical_received_snapshot,read_delivery_file
from sdd_data.delivery_received_source import received_export_config,prepare_received_inventory
from sdd_data.delivery_inventory import prepare_inventory
from sdd_data.transform import TZ
from tests.test_delivery_export_files import csv_file,record
from tests.test_delivery_inventory import settings


class ReceivedSourceTests(unittest.TestCase):
    def test_absent_disabled_and_unqualified_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'data').mkdir()
            self.assertIsNone(received_export_config(root))
            path=root/'data/delivery-received-export.json';path.write_text('{"enabled":false}')
            self.assertIsNone(received_export_config(root))
            path.write_text('{"enabled":true,"qualified":false}')
            with self.assertRaises(ExportIncomplete):received_export_config(root)

    def test_canonical_accepts_valid_file_rejects_scope_checksum_and_inventory_mismatch(self):
        stamp=int(datetime(2026,12,11,9,tzinfo=TZ).timestamp());window=CreateWindow(stamp,stamp+1)
        file=read_delivery_file(csv_file());receipt={'task_id':1,'station_id':4232,'window':[stamp,stamp+1],'sha256':file.sha256,'export_status':2}
        rows,proof=canonical_received_snapshot(file,receipt,window=window,station_id=4232,station_name='Synthetic Hub')
        self.assertEqual(len(rows),1);self.assertIsNone(rows[0]['create_time']);self.assertFalse(proof['file_record_limit_zero_treated_as_unlimited'])
        for invalid in [{**receipt,'export_status':1},{**receipt,'station_id':1},{**receipt,'sha256':'wrong'},{**receipt,'window':[stamp-1,stamp]}]:
            with self.assertRaises(ExportIncomplete):canonical_received_snapshot(file,invalid,window=window,station_id=4232,station_name='Synthetic Hub')
        file.parts[0]['records']=10000
        with self.assertRaisesRegex(ExportIncomplete,'inventory'):
            canonical_received_snapshot(file,receipt,window=window,station_id=4232,station_name='Synthetic Hub')

    def run_prepare_fixture(self,mode='api_windows'):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'data').mkdir();s=settings(root)
            mapping={'values':[['Zone ID','Zone','Phường mới','Phường cũ','Quận & phường cũ'],['route-a','KV1','Phường A','Phường A','Quận 10 - Phường A']]}
            (root/'data/coverage-sa-4232.json').write_text(json.dumps(mapping),encoding='utf-8')
            headers=read_delivery_file(csv_file()).headers
            config={'enabled':True,'qualified':True,'station_id':4232,'station_name':'Synthetic Hub','initial_windows':10,'time_field':'received_time','timezone':'Asia/Ho_Chi_Minh','boundary_sha256':'a'*64,'schema_sha256':task_condition_fingerprint(headers),'completeness_sha256':'b'*64,'condition_template':{}}
            config['collection_mode']=mode
            (root/'data/delivery-received-export.json').write_text(json.dumps(config))
            observed=[]
            def fetch(window,*,journal,job_id,cancelled):
                observed.append((window,job_id));whole='-reference' in job_id or '-canonical' in job_id
                final='-canonical' in job_id
                # Canonical has a newly arrived second order; it must be kept,
                # rather than rejected for differing from the temporal union.
                rows=[record('SYNTH-ONE')]+([record('SYNTH-NEW')] if final else []) if whole else []
                file=read_delivery_file(csv_file(rows));receipt={'task_id':len(observed),'station_id':4232,'window':[window.start,window.stop],'sha256':file.sha256,'export_status':2}
                return file,receipt
            now=datetime(2026,12,11,10,tzinfo=TZ)
            with patch('sdd_data.delivery_received_source.SpxExportClient'),patch('sdd_data.delivery_received_source.DeliveryAMHubFileClient') as adapter,patch('sdd_data.delivery_received_source.datetime') as clock,patch.dict('os.environ',{'LOCALAPPDATA':directory}):
                clock.now.return_value=now;adapter.return_value.fetch.side_effect=fetch
                rows,stats=prepare_inventory(s,root=root,publication_job_id='synthetic-job')
            self.assertEqual({r['shipment_id'] for r in rows},{'SYNTH-ONE','SYNTH-NEW'})
            self.assertEqual(len(observed),12 if mode=='api_windows' else 1);self.assertEqual(stats['fetch']['initial_windows'],10)
            self.assertTrue(stats['source_complete']);self.assertEqual(stats['canonical']['unique_rows'],2)
            self.assertEqual(stats['temporal_skew']['arrived_since_collection'],2 if mode=='api_windows' else 0)
            self.assertTrue(all(r['create_time'] is None for r in rows))
            config['collection_mode']='api_windows' if mode=='canonical_local_windows' else 'canonical_local_windows'
            (root/'data/delivery-received-export.json').write_text(json.dumps(config))
            with patch.dict('os.environ',{'LOCALAPPDATA':directory}),patch('sdd_data.delivery_received_source.SpxExportClient') as fresh:
                with self.assertRaisesRegex(ExportIncomplete,'scope changed'):
                    prepare_inventory(s,root=root,publication_job_id='synthetic-job')
                fresh.assert_not_called()

    def test_prepare_received_source_never_uses_tracking_or_google_and_publishes_canonical_only(self):
        self.run_prepare_fixture()

    def test_optional_single_canonical_mode_has_ten_local_windows_and_one_task_call(self):
        self.run_prepare_fixture('canonical_local_windows')

