import sys,json,time,csv,io
from pathlib import Path
from datetime import datetime
from decimal import Decimal
from collections import Counter
sys.dont_write_bytecode=True;sys.path.insert(0,'C:/code/sdd-web-data')
from sdd_data.config import Settings
from sdd_data.source_control import Control
from sdd_data.delivery_inventory import InventoryStore
from sdd_data.delivery_export import task_condition_fingerprint
from sdd_data.transform import TZ
root=Path('C:/code/sdd-web-data');folder=root/'docs/delivery-export-incident-20261211';job=json.loads((folder/'run-intent.json').read_text())['response']['jobId'];s=Settings.load(root);control=Control(s)
out={'checked_at':time.time(),'job_id':job,'read_only':True,'ready':False}
try:
 response=control.session.get(control.url+'data_source_jobs',params={'id':'eq.'+job,'select':'id,status,phase,started_at,finished_at','limit':'1'},timeout=20);response.raise_for_status();out['job']=response.json()[0]
finally:control.close()
if out['job']['status']!='SUCCEEDED':print(json.dumps(out));sys.exit(0)
private=Path('C:/Users/SPXVN19681/AppData/Local/SDD/delivery-received-export')/task_condition_fingerprint({'job':job});body=json.loads((private/'prepared.json').read_text(encoding='utf-8'));expected={r['shipment_id']:r for r in body['records']};stats=body['stats'];task=stats['canonical']['task_id']
content=(private/f'task-{task}.download').read_bytes();raw={r['Order ID']:r for r in csv.DictReader(io.StringIO(content.decode('utf-8-sig'),newline=''))}
stored=[];store=InventoryStore(s)
try:
 for offset in range(0,100000,1000):
  page=store.request('GET','lmhub_inventory_rows',{'select':'snapshot_id,snapshot_at,shipment_id,create_time,received_time,report_date,ward,district,area,zone_id,status,order_type,cot_group,input_weight_kg::text','snapshot_id':'eq.'+job,'order':'shipment_id.asc','offset':str(offset),'limit':'1000'})
  stored+=page
  if len(page)<1000:break
 else:raise RuntimeError('DB_ROW_BUDGET')
finally:store.close()
actual={r['shipment_id']:r for r in stored};errors=Counter();common=set(actual)&set(expected)
for sid in common:
 got=actual[sid];want=expected[sid];source=raw[sid]
 if got['create_time'] is not None:errors['created_not_null']+=1
 if Decimal(got['input_weight_kg'])!=Decimal(source['Input Weight(Kg)']):errors['csv_kg_vs_db']+=1
 received=datetime.strptime(source['Received Time'],'%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ)
 if datetime.fromisoformat(got['received_time'])!=received:errors['csv_received_vs_db']+=1
 if got['report_date']!=received.date().isoformat():errors['report_date']+=1
 kind='WH' if 'warehouse' in source['Pickup Station'].casefold() else 'MP'
 cutoff=(12,0) if kind=='WH' else (12,30);clock=(received.hour,received.minute)
 date=received.date();cot=1 if clock<cutoff else 2
 if kind=='MP' and received.hour>=23:
  from datetime import timedelta
  date+=timedelta(days=1);cot=1
 if got['cot_group']!=f'{date.isoformat()} COT {cot}':errors['independent_cot']+=1
 for key in ['ward','district','area','zone_id','status','order_type']:
  if got[key]!=want[key]:errors[key]+=1
 if any(source[key].strip() not in ('','0','-1') for key in ['Driver ID','Driver Name']):errors['assigned_published']+=1
out.update(ready=True,source_task_id=task,stats=stats,source_physical_rows=len(raw),expected_eligible_rows=len(expected),database_rows=len(stored),unique_rows=len(actual),missing_ids=len(set(expected)-set(actual)),extra_ids=len(set(actual)-set(expected)),mismatches=dict(errors),data_days=dict(Counter(r['report_date'] for r in stored)),nonnull_weight=sum(r['input_weight_kg'] is not None for r in stored),null_create_time=sum(r['create_time'] is None for r in stored),all_passed=set(actual)==set(expected) and not errors and len(actual)==len(stored))
(Path('C:/Users/SPXVN19681/AppData/Local/SDD/delivery-export-incident-20261211')/'published-db-readback.json').write_text(json.dumps(stored,ensure_ascii=False),encoding='utf-8')
(folder/'production-reconciliation.json').write_text(json.dumps(out,ensure_ascii=False,indent=2),encoding='utf-8');print(json.dumps(out,ensure_ascii=False))
if not out['all_passed']:raise RuntimeError('LIVE_SOURCE_TO_DB_RECONCILIATION_FAILED')
