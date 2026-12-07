import unittest
from unittest.mock import Mock,patch
from sdd_data.wh_tracking import assign_wh_rider_areas,load_wh_rider_areas


class WhRiderAreaTests(unittest.TestCase):
    def test_only_missing_area_is_filled_by_normalized_id(self):
        rows=[{'area':'UNRESOLVED','driver_id':' 00123 ','district':'','ward':'','raw_status':'Delivered'},
              {'area':'KV1','driver_id':'123'},
              {'area':'UNRESOLVED','driver_id':'0','driver_name':'Same name'},
              {'area':'UNRESOLVED','driver_id':'999','driver_name':'Same name'}]
        actual=assign_wh_rider_areas(rows,{'123':'KV4'})
        self.assertEqual(actual[0],{**rows[0],'area':'KV4'})
        self.assertEqual(actual[1:],rows[1:])
        self.assertEqual(rows[0]['area'],'UNRESOLVED')

    def test_directory_is_paginated_and_conflicts_are_not_guessed(self):
        store=Mock()
        first=[{'rider_code':str(i),'kv':'KV1'} for i in range(1,501)]
        store.request.side_effect=[first,[{'rider_code':'001','kv':'KV2'},
                                         {'rider_code':'501','kv':'KV5'},
                                         {'rider_code':'502','kv':'KV6'}]]
        with patch('sdd_data.wh_tracking.WhRiderStore',return_value=store):
            areas=load_wh_rider_areas(Mock())
        self.assertNotIn('1',areas)
        self.assertEqual(areas['501'],'KV5')
        self.assertNotIn('502',areas)
        self.assertEqual(store.request.call_args_list[1].args[2]['offset'],'500')
        store.session.close.assert_called_once()

    def test_empty_or_failed_directory_does_not_publish_an_assumed_area(self):
        for page in [[],{},[{'rider_code':'0','kv':'KV4'}]]:
            store=Mock();store.request.return_value=page
            with patch('sdd_data.wh_tracking.WhRiderStore',return_value=store),self.assertRaises(RuntimeError):
                load_wh_rider_areas(Mock())


if __name__=='__main__':unittest.main()
