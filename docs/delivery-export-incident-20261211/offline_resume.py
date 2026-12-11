"""Resume a private COPY of real checkpoints; prohibit all network access."""
import json
import os
from pathlib import Path
import shutil
import sys
import time
from unittest.mock import patch
ROOT=Path('C:/code/sdd-web-data');sys.path.insert(0,str(ROOT))
from sdd_data.config import Settings
from sdd_data.delivery_export import task_condition_fingerprint
from sdd_data.delivery_received_source import prepare_received_inventory
folder=Path(__file__).parent
job=json.loads((folder/'run-intent.json').read_text(encoding='utf-8'))['response']['jobId']
digest=task_condition_fingerprint({'job':job})
base=Path(os.environ['LOCALAPPDATA'])/'SDD/delivery-incident-offline-resume'
target=base/'SDD/delivery-received-export'/digest
if target.exists():raise RuntimeError('RESUME_COPY_ALREADY_EXISTS')
source=Path(os.environ['LOCALAPPDATA'])/'SDD/delivery-received-export'/digest
shutil.copytree(source,target)
original=json.loads((source/'prepared.json').read_text(encoding='utf-8'))
began=time.monotonic()
with patch.dict(os.environ,{'LOCALAPPDATA':str(base)}),patch('requests.Session.send',side_effect=AssertionError('NETWORK_PROHIBITED')) as network:
    rows,stats=prepare_received_inventory(Settings.load(ROOT),root=ROOT,publication_job_id=job)
out={'real_checkpoint_copy':True,'source_job':job,'rows':len(rows),'same_records':rows==original['records'],'network_calls':network.call_count,'resumed_windows':stats['fetch']['resumed_windows'],'local_fetch_callbacks':stats['fetch']['fetch_calls'],'actual_existing_task_ids':stats['actual_export_tasks'],'seconds_local_only':round(time.monotonic()-began,6),'not_e2e':True}
(folder/'offline-resume.json').write_text(json.dumps(out,indent=2),encoding='utf-8')
print(json.dumps(out))
if not out['same_records'] or network.call_count or out['resumed_windows']!=10:raise RuntimeError('REAL_CHECKPOINT_RESUME_MISMATCH')
