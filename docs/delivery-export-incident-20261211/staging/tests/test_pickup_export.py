import csv
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from sdd_data.delivery_export import CreateWindow, ExportIncomplete, ExportSlice, initial_create_windows, task_condition_fingerprint
from sdd_data.delivery_export_checkpoint import ExportWindowCheckpoint
from sdd_data.delivery_export_source import CreateTimeBoundaryContract, csv_contract_digest
from sdd_data.pickup_export import PickupCsvContract, collect_pickup_exports, parse_pickup_csv
from sdd_data.pickup_export_source import (ExportCsvBatch, PickupExportOptions, PickupExportQualification,
    read_pickup_export_inventory, select_pickup_inventory_reader)
from sdd_data.pickup_inventory import prepare_pickup_inventory
from sdd_data.spx_export import ExportTaskJournal, export_scope
from sdd_data.transform import TZ, coverage_map
from datetime import datetime

START = int(datetime(2026, 12, 1, tzinfo=TZ).timestamp())
COLUMNS = {'Tracking': 'tracking_id', 'Shipment': 'shipment_id', 'Tao luc': 'create_time', 'Trang thai': 'order_status',
           'Station': 'pickup_station_id', 'Point': 'pickup_point_id', 'Point name': 'pickup_point_name',
           'Driver': 'driver_id', 'Zone': 'zone_name'}
CONTRACT = PickupCsvContract(COLUMNS, {'Created': '0', 'Assigned': '2'})

# Real SPX pickup export schema evidence from task 26128463 (ZIP of XLSX parts).
REAL_HEADERS = ["Order Number", "Pickup Point ID", "Seller Name", "Create Time", "Status(pickup order)", "Shopee Order SN", "Buyer Sort Code", "Pickup Time", "Pickup Driver", "DC Receive Time", "Assigned Time", "Bulky Type", "PickUp TaskNumber", "Shop ID/DOP ID", "ETA", "pickup attempts", "Seller�s Fault Times", "State", "District", "Seller Ward", "Seller Town", "Seller Postcode", "Pickup Service Type", "Manual PUPG", "Mapped PUPG"]
REAL_CONTRACT = PickupCsvContract({
    'Order Number': 'tracking_id',
    'Create Time': 'create_time',
    'Status(pickup order)': 'order_status',
    'Pickup Point ID': 'pickup_point_id',
    'pickup attempts': 'pickup_attempts',
    'Shopee Order SN': 'shopee_order_sn',
}, {'Assigned': '2', 'Created': '0'}, '%Y/%m/%d %H:%M:%S', TZ)
CONDITION = {'create_time': f'{START},{START+1}', 'pickup_station_ids': '4232'}
SCOPE = task_condition_fingerprint({'fixture': 'pickup-not-real'})

MAPPING = coverage_map([
    ["Zone ID", "Zone", "Phuong moi", "Phuong cu", "Quan & phuong cu"],
    ["route-a", "KV1", "Phuong 1", "Phuong 1", "Quan 10 - Phuong 1"],
])


def settings(root):
    from sdd_data.config import Settings
    return Settings(root, root, root / 'cookie', root / 'sa', 'https://example.supabase.co', 'test-only')


def pickup_row(identity='A', created=START, status='2'):
    return {'tracking_id': identity, 'shipment_id': identity, 'create_time': created,
            'order_status': status, 'pickup_station_id': '4232', 'pickup_point_id': 'P1',
            'pickup_point_name': 'Shop', 'driver_id': '', 'zone_name': 'route-a'}


def csv_bytes(**overrides):
    record = {'Tracking': 'A', 'Shipment': 'A', 'Tao luc': str(START), 'Trang thai': 'Assigned',
              'Station': '4232', 'Point': 'P1', 'Point name': 'Shop', 'Driver': '', 'Zone': 'route-a', **overrides}
    out = io.StringIO(newline='')
    writer = csv.DictWriter(out, fieldnames=list(COLUMNS)); writer.writeheader(); writer.writerow(record)
    return out.getvalue().encode('utf-8-sig')


def real_xlsx_bytes(rows):
    # Minimal XLSX builder for contract tests (no external deps).
    import zipfile
    from xml.sax.saxutils import escape
    def cell(ref, val):
        return f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(val))}</t></is></c>'
    def row_xml(rnum, values):
        cols = []
        n = 0
        for v in values:
            n += 1
            # letters
            s=''; x=n
            while x:
                x,rem = divmod(x-1,26); s=chr(65+rem)+s
            cols.append(cell(s+str(rnum), v))
        return f'<row r="{rnum}">' + ''.join(cols) + '</row>'
    sheet_rows = [row_xml(1, REAL_HEADERS)]
    for i, row in enumerate(rows, start=2):
        sheet_rows.append(row_xml(i, [row.get(h,'') for h in REAL_HEADERS]))
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<sheetData>' + ''.join(sheet_rows) + '</sheetData></worksheet>')
    wb = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
          '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>')
    rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>')
    ct = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/>'
          '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
          '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
          '</Types>')
    root_rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                 '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                 '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
                 '</Relationships>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf,'w') as z:
        z.writestr('[Content_Types].xml', ct)
        z.writestr('_rels/.rels', root_rels)
        z.writestr('xl/workbook.xml', wb)
        z.writestr('xl/_rels/workbook.xml.rels', rels)
        z.writestr('xl/worksheets/sheet1.xml', sheet)
    return buf.getvalue()


def real_zip_bytes(parts_rows):
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf,'w') as z:
        for i, rows in enumerate(parts_rows):
            name = 'pickup_order_20261211.xlsx' if i == 0 else f'pickup_order_20261211_{i}.xlsx'
            z.writestr(name, real_xlsx_bytes(rows))
    return buf.getvalue()


class FixtureAdapter:
    session_scope = 'synthetic-account-only'
    pickup_filters = {'pickup_station_ids': '4232'}
    csv_contract = CONTRACT
    boundary_contract = CreateTimeBoundaryContract('fixture_pickup_time', True, 'Asia/Ho_Chi_Minh', SCOPE, True)
    biz_name = 'fleet_order'
    export_name = 'export_forward_order'

    def __init__(self, window, count=20, status='2'):
        self.records = []
        self.calls = []
        self.creates = 0
        for i in range(count):
            created = window.start + i * max(1, (window.stop - window.start) // max(1, count))
            self.records.append({'tracking_id': f'PU-{i:06d}', 'shipment_id': f'PU-{i:06d}', 'create_time': created,
                'order_status': status, 'pickup_station_id': '4232', 'pickup_point_id': 'P1',
                'pickup_point_name': 'Shop', 'driver_id': '', 'zone_name': 'route-a'})

    def condition(self, window):
        return {**self.boundary_contract.encode(window), **self.pickup_filters}

    def count_unique(self, window):
        return len([r for r in self.records if window.start <= r['create_time'] < window.stop])

    def fetch_csv(self, window, *, journal, job_id):
        self.calls.append(window)
        records = [r for r in self.records if window.start <= r['create_time'] < window.stop]
        condition = self.condition(window)
        def create():
            self.creates += 1
            return self.creates
        task_id = journal.acquire(job_id, export_scope('4232', condition), create)
        out = io.StringIO(newline=''); writer = csv.DictWriter(out, fieldnames=list(COLUMNS)); writer.writeheader()
        for record in records[:10000]:
            writer.writerow({h: ('Created' if record['order_status'] == '0' else 'Assigned') if field == 'order_status' else record[field]
                             for h, field in COLUMNS.items()})
        task = {'task_id': task_id, 'station_id': 4232, 'biz_name': 'fleet_order', 'export_name': 'export_forward_order',
                'condition': json.dumps(condition), 'export_status': 2}
        return ExportCsvBatch(out.getvalue().encode('utf-8-sig'), task, len(records), len(records) > 10000)

    def reconcile_union(self, window, rows):
        expected = {r['tracking_id']: r for r in self.records if window.start <= r['create_time'] < window.stop}
        return expected == {r['tracking_id']: r for r in rows}


def options(window, adapter, job='pickup-synth'):
    proof = PickupExportQualification(adapter.session_scope, SCOPE, SCOPE, csv_contract_digest(adapter.csv_contract), SCOPE, True)
    return PickupExportOptions(True, job, window, adapter, proof)


class PickupExportTests(unittest.TestCase):
    def test_default_off_and_missing_qualification_fail_closed(self):
        self.assertEqual(select_pickup_inventory_reader(station_id='4232'), 'tracking')
        self.assertEqual(select_pickup_inventory_reader(PickupExportOptions(), station_id='4232'), 'tracking')
        with self.assertRaises(ExportIncomplete):
            select_pickup_inventory_reader(PickupExportOptions(enabled=True), station_id='4232')

    def test_parse_and_filter_contract(self):
        rows = parse_pickup_csv(csv_bytes(), CONTRACT, CreateWindow(START, START + 1), '4232')
        self.assertEqual(rows[0]['tracking_id'], 'A')
        self.assertEqual(rows[0]['order_status'], '2')
        with self.assertRaises(ExportIncomplete):
            parse_pickup_csv(csv_bytes(**{'Station': '9999'}), CONTRACT, CreateWindow(START, START + 1), '4232')
        with self.assertRaises(ExportIncomplete):
            parse_pickup_csv(csv_bytes(**{'Trang thai': 'Delivered'}), CONTRACT, CreateWindow(START, START + 1), '4232')

    def test_real_pickup_zip_xlsx_schema_and_timezone(self):
        # Real evidence (task 26128463): ZIP of XLSX parts, 23,669 rows total.
        row = {h: '' for h in REAL_HEADERS}
        row.update({'Order Number': '251127A1B2C3D4', 'Pickup Point ID': 'PUP202605092FKTY', 'Create Time': '2026/12/11 09:51:25',
                    'Status(pickup order)': 'Created', 'Shopee Order SN': 'SPX123', 'pickup attempts': '0'})
        row2 = dict(row); row2.update({'Order Number': '251127A1B2C3D5', 'Status(pickup order)': 'Assigned', 'Create Time': '2026/12/10 17:13:05'})
        content = real_zip_bytes([[row, row2], [dict(row, **{'Order Number': '251127A1B2C3D6'})]])
        # window covers all three
        start = int(datetime(2026, 12, 10, 0, 0, 0, tzinfo=TZ).timestamp())
        stop = int(datetime(2026, 12, 11, 23, 59, 59, tzinfo=TZ).timestamp()) + 1
        from sdd_data.pickup_export import parse_pickup_export_content
        parsed = parse_pickup_export_content(content, REAL_CONTRACT, CreateWindow(start, stop), '4232')
        self.assertEqual(len(parsed), 3)
        by = {r['tracking_id']: r for r in parsed}
        self.assertEqual(by['251127A1B2C3D4']['order_status'], '0')
        self.assertEqual(by['251127A1B2C3D5']['order_status'], '2')
        self.assertEqual(by['251127A1B2C3D4']['pickup_station_id'], '4232')  # filled from qualified scope
        self.assertEqual(by['251127A1B2C3D4']['create_time'], int(datetime(2026, 12, 11, 9, 51, 25, tzinfo=TZ).timestamp()))
        # timezone must be explicit
        no_tz = PickupCsvContract(REAL_CONTRACT.columns, REAL_CONTRACT.status_values, '%Y/%m/%d %H:%M:%S', None)
        with self.assertRaises(ExportIncomplete):
            parse_pickup_export_content(content, no_tz, CreateWindow(start, stop), '4232')

    def test_ten_windows_resume_and_checkpoint(self):
        window = CreateWindow(START, START + 100)
        adapter = FixtureAdapter(window)
        opts = options(window, adapter)
        with tempfile.TemporaryDirectory() as folder:
            rows, stats = read_pickup_export_inventory(settings(Path(folder)), root=Path(folder), options=opts)
            self.assertEqual(len(rows), 20)
            self.assertEqual(stats['initial_windows'], 10)
            self.assertEqual(adapter.creates, 10)
            adapter.fetch_csv = Mock(side_effect=AssertionError('must reuse completed windows'))
            replay, replayed = read_pickup_export_inventory(settings(Path(folder)), root=Path(folder), options=opts)
            self.assertEqual(replay, rows)
            self.assertEqual(replayed['resumed_windows'], 10)
            self.assertEqual(replayed['fetch_calls'], 0)

    def test_conflict_and_natural_mismatch_fail_closed(self):
        def fetch(window):
            return ExportSlice([pickup_row(), {**pickup_row(), 'driver_id': 'x'}], 1, 7)
        with self.assertRaises(ExportIncomplete):
            collect_pickup_exports(CreateWindow(START, START + 1), fetch, expected_unique=1)
        window = CreateWindow(START, START + 100)
        adapter = FixtureAdapter(window)
        adapter.reconcile_union = Mock(return_value=False)
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ExportIncomplete, 'does not reconcile'):
                read_pickup_export_inventory(settings(Path(folder)), root=Path(folder), options=options(window, adapter))

    def test_prepare_inventory_export_path_does_not_call_tracking_client(self):
        window = CreateWindow(START, START + 100)
        adapter = FixtureAdapter(window, status='2')  # Assigned rows pass pickup backlog filter
        opts = options(window, adapter)
        with tempfile.TemporaryDirectory() as folder, patch('sdd_data.pickup_inventory.load_coverage', return_value=MAPPING), patch('sdd_data.pickup_inventory.PickupInventoryClient') as legacy_cls:
            client = legacy_cls.return_value
            client.fetch_today_tasks.return_value = {'point_riders': {}, 'accepted_pids': set()}
            client.routes.return_value = ({}, 0)
            client.fetch_point_details.return_value = {'P1': {'district': '', 'full_address': '', 'point_address': ''}}
            rows, stats = prepare_pickup_inventory(settings(Path(folder)), root=Path(folder), export_options=opts)
            self.assertTrue(stats['source_complete'])
            self.assertEqual(len(rows), 20)
            self.assertEqual(stats['input'], 20)
            # export path must not use tracking-order search
            self.assertFalse(client.fetch_all_pickup_orders.called)

    def test_cap_split_and_single_second_fail_closed(self):
        calls = []
        def fetch(window):
            calls.append(window)
            if window.stop - window.start == 2:
                return ExportSlice([pickup_row(str(i), START + i % 2) for i in range(10000)], 10000, 7)
            return ExportSlice([pickup_row(str(i), window.start) for i in range(window.start - START, 10000, 2)], 5000, 8 + window.start - START)
        rows, stats = collect_pickup_exports(CreateWindow(START, START + 2), fetch, expected_unique=10000, initial_parts=1)
        self.assertEqual(len(rows), 10000)
        self.assertEqual(len(calls), 3)
        with self.assertRaises(ExportIncomplete):
            collect_pickup_exports(CreateWindow(START, START + 1), lambda w: ExportSlice([pickup_row(str(i)) for i in range(10000)], 10000, 7))


if __name__ == '__main__':
    unittest.main()
