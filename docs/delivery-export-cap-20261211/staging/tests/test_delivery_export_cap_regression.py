"""AM_HUB size is not truncation evidence; synthetic fixtures only."""
from datetime import datetime
import unittest

from sdd_data.delivery_export import CreateWindow,ExportIncomplete
from sdd_data.delivery_export_files import canonical_received_snapshot,read_delivery_file
from sdd_data.transform import TZ
from tests.test_delivery_export_files import csv_file,record,zipped


class CapRegressionTests(unittest.TestCase):
    def canonical(self,file,**extra):
        stamp=int(datetime(2026,12,11,9,tzinfo=TZ).timestamp())
        receipt={'task_id':123,'station_id':4232,'window':[stamp,stamp+1],
                 'sha256':file.sha256,'export_status':2,'file_record_limit':0,**file.summary(),**extra}
        return canonical_received_snapshot(file,receipt,window=CreateWindow(stamp,stamp+1),station_id=4232,station_name='Synthetic Hub')

    def test_real_observed_counts_and_exact_old_boundary_are_accepted(self):
        for count in (9999,10000,10001,11701,13291):
            with self.subTest(count=count):
                file=read_delivery_file(csv_file([record(str(i)) for i in range(count)]))
                rows,proof=self.canonical(file)
                self.assertEqual(len(rows),count)
                self.assertEqual(proof['physical_rows'],count)
                self.assertIsNone(proof['part_cap'])
                self.assertFalse(proof['independent_server_count_available'])
                self.assertFalse(proof['file_record_limit_zero_treated_as_unlimited'])
                self.assertIn('No independent server total',proof['evidence_limitation'])

    def test_all_multipart_rows_are_read_even_when_a_part_exceeds_old_boundary(self):
        rows=[record(str(i)) for i in range(13291)]
        file=read_delivery_file(zipped([('part1.csv',csv_file(rows[:11701])),('part2.csv',csv_file(rows[11701:]))]))
        actual,proof=self.canonical(file)
        self.assertEqual(len(actual),13291);self.assertEqual(proof['parts'],2)
        with self.assertRaises(ExportIncomplete):self.canonical(file,parts=file.parts[:1])

    def test_explicit_truncation_or_server_limit_still_rejects(self):
        file=read_delivery_file(csv_file([record(str(i)) for i in range(10)]))
        for metadata in ({'truncated':True},{'is_truncated':True},{'file_record_limit':10},{'file_record_limit':5},{'file_record_limit':-1},{'file_record_limit':'0'}):
            with self.subTest(metadata=metadata),self.assertRaises(ExportIncomplete):self.canonical(file,**metadata)
        self.assertEqual(len(self.canonical(file,file_record_limit=11)[0]),10)

    def test_receipt_count_hash_task_and_part_mismatches_reject(self):
        file=read_delivery_file(csv_file())
        for metadata in ({'task_id':0},{'task_id':True},{'sha256':'0'*64},{'rows':2},{'unique':2},{'bytes':1},{'parts':[]}):
            with self.subTest(metadata=metadata),self.assertRaises(ExportIncomplete):self.canonical(file,**metadata)

    def test_conflicting_duplicates_and_out_of_scope_reject(self):
        second=record();second[9]='2.5'
        with self.assertRaises(ExportIncomplete):self.canonical(read_delivery_file(csv_file([record(),second])))
        for index,value in ((1,'2026-12-11 09:00:01'),(2,'Delivered'),(3,'Other Hub'),(9,'NaN')):
            source=record();source[index]=value
            with self.subTest(index=index),self.assertRaises(ExportIncomplete):self.canonical(read_delivery_file(csv_file([source])))

    def test_malformed_truncated_csv_zip_and_record_expansion_budgets_reject(self):
        for blob in (csv_file()+b'"unterminated',csv_file([record()+['extra']]),zipped([('a.csv',csv_file())])[:-15]):
            with self.assertRaises(ExportIncomplete):read_delivery_file(blob)
        with self.assertRaises(ExportIncomplete):read_delivery_file(csv_file(),max_records=0)
        with self.assertRaises(ExportIncomplete):read_delivery_file(zipped([('a.csv',csv_file())]),max_expanded_bytes=1)
