"""Resume private copies of failed exact-task files through the candidate offline."""
import json
import os
from pathlib import Path
import shutil
import sys
from unittest.mock import patch
ROOT=Path('C:/code/sdd-web-data');folder=Path(__file__).parent
sys.path.insert(0,str(folder/'staging'))
from sdd_data.config import Settings
from sdd_data.delivery_export import task_condition_fingerprint
from sdd_data.delivery_received_source import prepare_received_inventory
private_base=Path(os.environ['LOCALAPPDATA'])/'SDD/delivery-cap-candidate-replay'
out=[]
for job in ['9c74deca-5448-400e-ab62-c78c276c7e90','f27f3945-f46c-4fcf-abc2-1b0974ccb8ec']:
    digest=task_condition_fingerprint({'job':job})
    source=Path(os.environ['LOCALAPPDATA'])/'SDD/delivery-received-export'/digest
    target=private_base/job/'SDD/delivery-received-export'/digest
    if target.exists():raise RuntimeError('CANDIDATE_REPLAY_ALREADY_EXISTS')
    shutil.copytree(source,target)
    with patch.dict(os.environ,{'LOCALAPPDATA':str(private_base/job)}),patch('requests.Session.send',side_effect=AssertionError('NO_NETWORK')) as network:
        rows,stats=prepare_received_inventory(Settings.load(ROOT),root=ROOT,publication_job_id=job)
    out.append({'job_id':job,'published':False,'network_calls':network.call_count,'physical_rows':stats['canonical']['physical_rows'],'unique_rows':stats['canonical']['unique_rows'],'eligible_rows':len(rows),'stats':stats,'normalized_output_sha256':task_condition_fingerprint(sorted(rows,key=lambda r:r['shipment_id']))})
(folder/'cached-candidate-validation.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps([{k:v for k,v in r.items() if k!='stats'} for r in out]))
