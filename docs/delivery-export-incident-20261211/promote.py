"""One-shot collector-only promotion; no web build, schedule change or restart."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time

ROOT=Path('C:/code/sdd-web-data')
sys.path.insert(0,str(ROOT))
from sdd_data.config import Settings
from sdd_data.runner import RunLock
from sdd_data.source_control import Control

FOLDER=ROOT/'docs/delivery-export-incident-20261211'
FILES=['sdd_data/delivery_export_metrics.py','sdd_data/spx_export.py','sdd_data/delivery_export_files.py','sdd_data/delivery_received_source.py','sdd_data/source_job.py']

def digest(path):return hashlib.sha256(path.read_bytes()).hexdigest()

def main():
    if (FOLDER/'promotion.json').exists():raise RuntimeError('PROMOTION_ALREADY_RECORDED')
    baseline=json.loads((FOLDER/'baseline-hashes.json').read_text())
    control=Control(Settings.load(ROOT))
    try:
        with RunLock(ROOT/'data/delivery-inventory-worker.lock'):
            response=control.session.get(control.url+'data_source_jobs',params={'source_id':'eq.delivery_inventory','status':'in.(QUEUED,RUNNING,CANCEL_REQUESTED)','select':'id,status'},timeout=25)
            response.raise_for_status()
            if response.json():raise RuntimeError('ACTIVE_DELIVERY_JOB')
            private=Path(os.environ['LOCALAPPDATA'])/'SDD/delivery-received-export'
            deadlines=[]
            for path in private.glob('*/tasks.sqlite'):
                with sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True) as db:
                    deadlines.append(db.execute('SELECT coalesce(max(retry_at),0) FROM delivery_create_rejections').fetchone()[0])
            if max(deadlines,default=0)+2>time.time():raise RuntimeError('RECORDED_COOLDOWN_ACTIVE')
            for name in FILES:
                target=ROOT/name
                if name in baseline:
                    if digest(target)!=baseline[name]:raise RuntimeError('SOURCE_BASELINE_CHANGED:'+name)
                elif target.exists():raise RuntimeError('NEW_MODULE_ALREADY_EXISTS')
            config_path=ROOT/'data/delivery-received-export.json'
            config=json.loads(config_path.read_text(encoding='utf-8'))
            if config.get('collection_mode','api_windows')!='api_windows':raise RuntimeError('CONFIG_MODE_ALREADY_CHANGED')
            backup=FOLDER/'before';backup.mkdir()
            for name in FILES:
                target=ROOT/name
                if target.exists():
                    saved=backup/name;saved.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(target,saved)
            shutil.copyfile(config_path,backup/'delivery-received-export.json')
            manifest={name:digest(FOLDER/'staging'/name) for name in FILES}
            for name in FILES:
                target=ROOT/name;pending=target.with_suffix('.incident-pending')
                shutil.copyfile(FOLDER/'staging'/name,pending);pending.replace(target)
            config['collection_mode']='canonical_local_windows'
            pending=config_path.with_suffix('.incident-pending');pending.write_text(json.dumps(config,ensure_ascii=False,indent=2)+'\n',encoding='utf-8');pending.replace(config_path)
            out={'promoted_at':time.time(),'files':manifest,'config_sha256':digest(config_path),'collection_mode':config['collection_mode'],'previous_mode':'api_windows','active_delivery_jobs':0,'latest_recorded_retry_at':max(deadlines,default=0),'daemon_restarted':False,'web_deployed':False,'schedule_changed':False}
            (FOLDER/'promotion.json').write_text(json.dumps(out,indent=2))
            print(json.dumps(out))
    finally:control.close()

if __name__=='__main__':main()
