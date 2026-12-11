"""Enqueue exactly one newly scoped source job, journalling before the RPC."""
import json
from datetime import datetime
from pathlib import Path
import sys
import time
ROOT=Path('C:/code/sdd-web-data');sys.path.insert(0,str(ROOT))
from sdd_data.config import Settings
from sdd_data.source_control import Control
from sdd_data.transform import TZ

folder=ROOT/'docs/delivery-export-incident-20261211';intent=folder/'run-intent.json'
if intent.exists():raise RuntimeError('INTENT_ALREADY_EXISTS_DO_NOT_REENQUEUE')
if not (folder/'promotion.json').exists():raise RuntimeError('PROMOTION_REQUIRED')
c=Control(Settings.load(ROOT))
try:
    r=c.session.get(c.url+'data_source_jobs',params={'source_id':'eq.delivery_inventory','status':'in.(QUEUED,RUNNING,CANCEL_REQUESTED)','select':'id,status'},timeout=25);r.raise_for_status()
    if r.json():raise RuntimeError('ACTIVE_DELIVERY_JOB')
    payload={'p_source':'delivery_inventory','p_action':'run','p_day':datetime.now(TZ).date().isoformat(),'p_actor':None}
    out={'state':'requesting','requested_local_at':time.time(),'payload':payload};intent.write_text(json.dumps(out,indent=2),encoding='utf-8')
    out['response']=c.rpc('control_data_source',**payload);out['state']='acknowledged'
    pending=intent.with_suffix('.pending');pending.write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8');pending.replace(intent);print(json.dumps(out,ensure_ascii=True))
finally:c.close()
