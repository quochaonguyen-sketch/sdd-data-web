"""No network: validate all cached real-file fields without publishing capped data."""
import json
import os
from pathlib import Path
import sqlite3
import sys
ROOT=Path('C:/code/sdd-web-data');sys.path.insert(0,str(ROOT))
from sdd_data.delivery_export import task_condition_fingerprint,CreateWindow
from sdd_data.delivery_export_files import read_delivery_file,normalize_delivery_rows
folder=Path(__file__).parent;out=[]
for job in ['9c74deca-5448-400e-ab62-c78c276c7e90','f27f3945-f46c-4fcf-abc2-1b0974ccb8ec']:
    private=Path(os.environ['LOCALAPPDATA'])/'SDD/delivery-received-export'/task_condition_fingerprint({'job':job})
    if not private.exists():continue
    plan=json.loads((private/'plan.json').read_text());window=CreateWindow(plan['start'],plan['stop'])
    with sqlite3.connect('file:'+str(private/'tasks.sqlite')+'?mode=ro',uri=True) as db:
        tasks=db.execute('SELECT task_id,state FROM export_tasks').fetchall()
        rejections=db.execute('SELECT count(*) FROM delivery_create_rejections').fetchone()[0]
    entry={'job_id':job,'task_journal':tasks,'rate_rejections':rejections,'files':[]}
    for receipt_path in private.glob('*.receipt.json'):
        receipt=json.loads(receipt_path.read_text(encoding='utf-8'));blob=(private/f'task-{receipt["task_id"]}.download').read_bytes();file=read_delivery_file(blob)
        rows=normalize_delivery_rows(file,window=window,station_id=4232,station_name='52-HCM SDD-01 Hub')
        entry['files'].append({'receipt':receipt,'valid_received_station_status_weight_rows':len(rows),'unique_ids':len({r['shipment_id'] for r in rows}),'null_create_time':sum(r['create_time'] is None for r in rows),'csv_terminal_newline':blob.endswith(b'\n'),'checksum_matches':receipt['sha256']==file.sha256,'would_publish':False,'completeness_proven':False})
    out.append(entry)
(folder/'cached-file-validation.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps(out))
