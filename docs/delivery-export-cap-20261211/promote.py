"""Minimal one-module promotion; preserve config, SQL, daemon and Pickup files."""
import difflib
import hashlib
import json
from pathlib import Path
import shutil
import sys
import time
ROOT=Path('C:/code/sdd-web-data');sys.path.insert(0,str(ROOT))
from sdd_data.config import Settings
from sdd_data.runner import RunLock
from sdd_data.source_control import Control
folder=Path(__file__).parent
names=['sdd_data/delivery_export_files.py','tests/test_delivery_received_source.py','tests/test_delivery_export_incident.py','tests/test_delivery_export_cap_regression.py']
baseline=json.loads((folder/'baseline-hashes.json').read_text())
sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
if (folder/'promotion.json').exists():raise RuntimeError('ALREADY_PROMOTED')
c=Control(Settings.load(ROOT))
try:
    with RunLock(ROOT/'data/delivery-inventory-worker.lock'):
        r=c.session.get(c.url+'data_source_jobs',params={'source_id':'eq.delivery_inventory','status':'in.(QUEUED,RUNNING,CANCEL_REQUESTED)','select':'id,status'},timeout=25);r.raise_for_status()
        if r.json():raise RuntimeError('ACTIVE_DELIVERY_JOB')
        for name in names:
            if name in baseline:
                if sha(ROOT/name)!=baseline[name]:raise RuntimeError('BASELINE_CHANGED:'+name)
            elif (ROOT/name).exists():raise RuntimeError('NEW_FILE_EXISTS:'+name)
        config_hash=sha(ROOT/'data/delivery-received-export.json')
        preserved={name:sha(ROOT/name) for name in ['sdd_data/source_job.py','sdd_data/spx_export.py','sdd_data/delivery_received_source.py','sdd_data/pickup_inventory.py']}
        diff=[]
        for name in names:
            old=ROOT/name;new=folder/'staging'/name
            if old.exists():
                backup=folder/'before'/name;backup.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(old,backup)
            diff.extend(difflib.unified_diff(old.read_text(encoding='utf-8').splitlines(True) if old.exists() else [],new.read_text(encoding='utf-8').splitlines(True),fromfile='before/'+name,tofile='after/'+name))
            pending=old.with_suffix('.capfix-pending');shutil.copyfile(new,pending);pending.replace(old)
        (folder/'review.diff').write_text(''.join(diff),encoding='utf-8')
        out={'promoted_at':time.time(),'files':{name:sha(ROOT/name) for name in names},'config_unchanged_sha256':config_hash,'preserved_files':preserved,'active_delivery_jobs':0,'config_changed':False,'sql_changed':False,'daemon_restarted':False,'web_deployed':False}
        (folder/'promotion.json').write_text(json.dumps(out,indent=2),encoding='utf-8');print(json.dumps(out))
finally:c.close()
