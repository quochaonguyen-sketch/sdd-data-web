import csv
from datetime import date
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch,Mock

from sdd_data.coverage_aliases import alias_coverage
from sdd_data.wh_tracking import load_wh_coverage,build_rows


HEADERS=['Khu vực','Phường mới','Quận & phường cũ','Quận cũ','Phường cũ','Zone ID',
         'Phường cũ','Deli Sorcode HCM','Zone ID+Hub_Code_NDD','Khu vực v2','SubZone v2','Zone ID v2']
ROW=['Khu vực 4','Phường Mới','Quận 1-Phường A','Quận 1','Phường A','OLD',
     'Phường A','','OLD-A51-172','Khu vực 3','1','NEW']


class WhCoverageTests(unittest.TestCase):
    def test_local_csv_bypasses_google_and_uses_explicit_area_column(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);file=root/'config/mappings/wh-coverage.csv'
            file.parent.mkdir(parents=True)
            with file.open('w',encoding='utf-8-sig',newline='') as handle:
                csv.writer(handle).writerows([HEADERS,ROW])
            with patch('sdd_data.wh_tracking.load_coverage') as google:
                mapping,authoritative=load_wh_coverage(Mock(),root)
            google.assert_not_called();self.assertTrue(authoritative)
            self.assertEqual(mapping['new']['area'],'KV3')
            self.assertEqual(mapping['old']['area'],'KV3')

    def test_build_keeps_csv_area_even_if_old_geographic_rule_differs(self):
        mapping=alias_coverage([HEADERS,ROW],prefer_source_area=True)
        orders=[{'shipment_id':'FIXTURE','order_status':1,'zone_id':'NEW','buyer_addr_district':'Quận 1'}]
        rows=build_rows(orders,mapping,date(2026,12,7),authoritative_mapping=True)
        self.assertEqual(rows[0]['area'],'KV3')
        orders[0]['zone_id']='MISSING'
        self.assertEqual(build_rows(orders,mapping,date(2026,12,7),authoritative_mapping=True)[0]['area'],'UNRESOLVED')

    def test_spf_is_not_assigned_to_a_numbered_area(self):
        row=[*ROW];row[9]='SPF'
        mapping=alias_coverage([HEADERS,row],prefer_source_area=True)
        order={'shipment_id':'FIXTURE','order_status':1,'zone_id':'NEW','buyer_addr_district':'Quận 1'}
        self.assertEqual(build_rows([order],mapping,date(2026,12,7),authoritative_mapping=True)[0]['area'],'UNRESOLVED')

    def test_other_source_geography_remains_unchanged(self):
        self.assertEqual(alias_coverage([HEADERS,ROW])['new']['area'],'KV4')


if __name__=='__main__':unittest.main()
