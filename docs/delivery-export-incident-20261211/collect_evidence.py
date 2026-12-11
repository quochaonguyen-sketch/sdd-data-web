"""Read-only DB/journal/receipt timing evidence; never exposes row IDs or auth."""
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
ROOT=Path('C:/code/sdd-web-data');sys.path.insert(0,str(ROOT))
from sdd_data.config import Settings
from sdd_data.source_control import Control
from sdd_data.delivery_export import task_condition_fingerprint
folder=Path(__file__).parent
c=Control(Settings.load(ROOT))
try:
    r=c.session.get(c.url+'data_source_jobs',params={'requested_at':'gte.2026-12-11T07:00:00Z','select':'id,source_id,status,phase,requested_at,started_at,finished_at,events,worker_id','order':'requested_at.asc','limit':'500'},timeout=25);r.raise_for_status();jobs=r.json()
finally:c.close()
def stamp(s):return datetime.fromisoformat(s).timestamp() if s else None
deliveries=[j for j in jobs if j['source_id']=='delivery_inventory']
result={'checked_at':time.time(),'jobs':[],'same_delivery_job_overlaps':[],'other_source_overlaps':[]}
for job in deliveries:
    item={'job':job,'queue_admission_seconds':round(stamp(job['started_at'])-stamp(job['requested_at']),6) if job['started_at'] else None}
    if job['finished_at']:item['job_e2e_seconds']=round(stamp(job['finished_at'])-stamp(job['started_at']),6)
    private=Path(os.environ['LOCALAPPDATA'])/'SDD/delivery-received-export'/task_condition_fingerprint({'job':job['id']})
    if private.exists():
        with sqlite3.connect('file:'+str(private/'tasks.sqlite')+'?mode=ro',uri=True) as db:
            tasks=db.execute('SELECT task_id,state,intent_at FROM export_tasks ORDER BY intent_at').fetchall()
            rejects=db.execute('SELECT rejected_at,retry_at FROM delivery_create_rejections ORDER BY rejected_at').fetchall()
        item.update(actual_export_tasks=len({t[0] for t in tasks if t[0]}),rate_rejections=len(rejects),rate_backoff_recorded_seconds=sum(b-a for a,b in rejects),task_journal=tasks)
        receipts=[json.loads(p.read_text(encoding='utf-8')) for p in private.glob('*.receipt.json')]
        item['server_queue_plus_export_seconds']=sum(r['export_updated_at']-r['export_created_at'] for r in receipts if type(r.get('export_updated_at')) is int and type(r.get('export_created_at')) is int)
        item['physical_receipts']=[{k:r.get(k) for k in ['task_id','rows','unique','parts','bytes','export_created_at','export_updated_at']} for r in receipts]
        if (private/'prepared.json').exists():
            body=json.loads((private/'prepared.json').read_text(encoding='utf-8'));item['prepared_stats']=body['stats'];item['prepared_rows']=len(body['records'])
        if (private/'progress.json').exists():item['progress']=json.loads((private/'progress.json').read_text())
    result['jobs'].append(item)
    if not job['started_at']:continue
    start,end=stamp(job['started_at']),stamp(job['finished_at']) or time.time()
    for other in jobs:
        if other['id']==job['id'] or not other['started_at']:continue
        overlap=min(end,stamp(other['finished_at']) or time.time())-max(start,stamp(other['started_at']))
        if overlap>0:
            key='same_delivery_job_overlaps' if other['source_id']=='delivery_inventory' else 'other_source_overlaps'
            result[key].append({'delivery_job':job['id'],'other_job':other['id'],'other_source':other['source_id'],'overlap_seconds':round(overlap,3)})
result['historical_limitations']='Historical create HTTP, polling HTTP/sleep, download, parse, checkpoint durations were not instrumented; recorded backoff is the journal deadline sum, not a measured monotonic span. Server queue and execution cannot be separated from ctime/mtime.'
(folder/'job-timing-evidence.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
print(json.dumps({'delivery_jobs':[(j['job']['id'],j['job']['status'],j.get('job_e2e_seconds'),j.get('actual_export_tasks'),j.get('rate_rejections')) for j in result['jobs']],'same_delivery_overlaps':len(result['same_delivery_job_overlaps']),'cross_source_overlaps':len(result['other_source_overlaps'])}))
