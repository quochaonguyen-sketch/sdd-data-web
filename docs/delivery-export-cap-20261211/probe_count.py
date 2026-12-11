"""One bounded read-only search using the frontend-qualified AM_HUB endpoint."""
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch
ROOT=Path('C:/code/sdd-web-data');sys.path.insert(0,str(ROOT))
from sdd_data.config import Settings
from sdd_data.delivery_export import task_condition_fingerprint
from sdd_data.spx_export import SpxExportClient
from sdd_data.auth import CookieManager
folder=Path(__file__).parent
job='9c74deca-5448-400e-ab62-c78c276c7e90'
private=Path(os.environ['LOCALAPPDATA'])/'SDD/delivery-received-export'/task_condition_fingerprint({'job':job})
plan=json.loads((private/'plan.json').read_text())
body={'tracking_status':'1','received_time':f'{plan["start"]},{plan["stop"]-1}','current_station_ids':[4232],'count':1,'page_no':1}
with patch.object(CookieManager,'browser_login',side_effect=RuntimeError('GUI_DISABLED')):
    c=SpxExportClient(Settings.load(ROOT))
    try:
        r=c.session().get('https://spx.shopee.vn/api/admin/tracking/am_hub/forward/search',params={**body,'current_station_ids':'4232'},timeout=(10,30),allow_redirects=False)
        try:data=r.json()
        except ValueError:data={}
        payload=data.get('data',{})
        out={'checked_at':time.time(),'task_creation_calls':0,'endpoint':'GET /api/admin/tracking/am_hub/forward/search','request':body,'http':r.status_code,'retcode':data.get('retcode'),'top_keys':list(data),'data_keys':list(payload) if isinstance(payload,dict) else None}
        if isinstance(payload,dict):
            out['count_fields']={k:v for k,v in payload.items() if type(v) in (int,bool,float) or k in ['total','count','cursor','has_more','total_count','page_no']}
            out['list_lengths']={k:len(v) for k,v in payload.items() if isinstance(v,list)}
            rows=payload.get('list') or payload.get('order_list') or []
            if rows:out['row_keys']=list(rows[0])
        (folder/'count-probe.json').write_text(json.dumps(out,indent=2),encoding='utf-8')
        print(json.dumps(out))
    finally:c.close()
