"""Pure SPX Delivery export files. No tracking, address, AWB or product API calls.

The actual AM_HUB create endpoint and body were observed in the frontend and
qualified by task 26133840. File schema can still prevent safe publication.
"""
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
import copy
import csv
import hashlib
import io
import json
import re
import time
import math
from contextlib import nullcontext
from pathlib import Path
import zipfile
from xml.etree import ElementTree as ET

import requests

from .delivery_export import CreateWindow, ExportIncomplete, task_condition_fingerprint
from .spx_export import export_scope, ExportTaskJournal, require_task_scope
from .transform import TZ

CREATE_ENDPOINT = 'https://spx.shopee.vn/api/admin/tracking/am_hub/forward/export'
STORAGE_HOSTS = frozenset({'sdown-bs-vn.file.susercontent.com', 'sdown-ws-vn.file.susercontent.com', 'sdown-sp-vn.file.susercontent.com'})


class ExportCreateRejected(ExportIncomplete):
    """Only a definitive, documented rate rejection, never a transport timeout."""
    def __init__(self,retry_after=60):
        self.retry_after=max(60,min(900,retry_after))
        super().__init__('SPX rejected create with rate limit 90309999; bounded backoff required')


class ExportCreateCooldown(ExportIncomplete):
    def __init__(self,remaining):
        self.retry_after=max(1,min(900,math.ceil(remaining)+1))
        super().__init__('SPX create cooldown active; wait before reusing the same rejected intent')


class DeliveryExportTaskJournal(ExportTaskJournal):
    """Keep uncertain intents; retry only explicit rate rejections after cooldown."""
    def __init__(self,path,*,now=time.time,max_rejections=3):
        super().__init__(path);self.now=now;self.max_rejections=max_rejections
        self.db.execute('CREATE TABLE IF NOT EXISTS delivery_create_rejections(job TEXT,scope TEXT,rejected_at REAL,retry_at REAL,PRIMARY KEY(job,scope,rejected_at))');self.db.commit()

    def acquire(self,job,scope,create_qualified_task):
        rejected=self.db.execute('SELECT count(*),max(retry_at) FROM delivery_create_rejections WHERE job=? AND scope=?',(job,scope)).fetchone()
        existing=self.task(job,scope)
        if existing and existing['task_id']:return existing['task_id']
        if rejected[0]>=self.max_rejections:raise ExportIncomplete('SPX create rejection retry budget exhausted; no background retry scheduled')
        if existing and existing['state']=='rate_rejected':
            remaining=(rejected[1] or 0)-self.now()
            if remaining>0:raise ExportCreateCooldown(remaining)
            with self.db:self.db.execute('DELETE FROM export_tasks WHERE job=? AND scope=? AND state=?',(job,scope,'rate_rejected'))
        rejection=[]
        def invoke():
            try:return create_qualified_task()
            except ExportCreateRejected as error:rejection.append(error);raise
        try:return super().acquire(job,scope,invoke)
        except ExportIncomplete:
            if rejection:
                at=self.now()
                # Conservative exponential fallback per exact rejected intent;
                # never shorten a server Retry-After or retry a lost response.
                rejection[0].retry_after=max(rejection[0].retry_after,min(900,60*(2**min(rejected[0],4))))
                with self.db:
                    self.db.execute('INSERT INTO delivery_create_rejections VALUES(?,?,?,?)',(job,scope,at,at+rejection[0].retry_after))
                    self.db.execute('UPDATE export_tasks SET state=? WHERE job=? AND scope=? AND task_id IS NULL',('rate_rejected',job,scope))
                raise rejection[0] from None
            raise

    def reconcile_rate_rejection(self,job,scope,*,http_status,error_code,is_login,attempt_at,retry_after=60):
        """Explicit recovery of a captured rejection for this exact pending intent.

        Do not call this for a timeout, an unassociated response or a task-list
        absence. Those remain uncertain regardless of elapsed time.
        """
        existing=self.task(job,scope)
        if http_status not in (403,429) or error_code not in (90309999,'90309999') or is_login is not True or not existing or existing['state']!='creating' or existing['task_id'] or not -1<=attempt_at-existing['intent_at']<=60:
            raise ExportIncomplete('Rate response does not prove rejection of this exact create intent')
        with self.db:
            self.db.execute('INSERT INTO delivery_create_rejections VALUES(?,?,?,?)',(job,scope,attempt_at,attempt_at+max(60,min(900,retry_after))))
            self.db.execute('UPDATE export_tasks SET state=? WHERE job=? AND scope=?',('rate_rejected',job,scope))

    def recover_filtered_task(self,job,scope,matching_tasks,*,station_id,request_body,expected_condition):
        """Recover a lost create response only with one exact full-condition task.

        Request bodies omit server defaults/header templates, so their digest
        cannot be compared directly to the server's expanded condition object.
        Both representations are validated separately; no latest-task fallback.
        """
        existing=self.task(job,scope)
        if not existing or existing['task_id'] or len(matching_tasks)!=1 or export_scope(station_id,request_body)!=scope:
            raise ExportIncomplete('Uncertain Delivery intent requires exactly one fully matched task')
        task=matching_tasks[0];identity=task.get('task_id')
        if type(identity) is not int or type(task.get('ctime')) is not int or task['ctime']<existing['intent_at']:
            raise ExportIncomplete('Recovered Delivery task is invalid or predates this exact intent')
        require_task_scope(task,task_id=identity,station_id=station_id,condition=expected_condition)
        with self.db:self.db.execute('UPDATE export_tasks SET task_id=?,state=? WHERE job=? AND scope=?',(identity,'recovered',job,scope))
HEADER_FIELDS = {
    'Order ID':'shipment_id', 'Created Time':'create_time', 'Create Time':'create_time',
    'Order Created Time':'create_time', 'create_time':'create_time',
    'Current Station Received Time':'current_station_received_time', 'Status':'order_status',
    'Received Time':'received_time', 'Input Weight(Kg)':'input_weight_kg',
    'Current Station':'current_station_name', 'Current Station ID':'current_station_id',
    'Driver ID':'driver_id', 'Driver Name':'driver_name', 'Pickup Station':'pickup_station_name',
    'Zone ID':'zone_id', 'Ward Name':'receiver_ward_name', 'District Name':'receiver_district_name',
}
FILE_REQUIRED_HEADERS = {'Order ID','Received Time','Input Weight(Kg)','Status','Current Station','Driver ID','Driver Name','Pickup Station','Zone ID','Ward Name'}


@dataclass
class DeliveryFile:
    rows: list[dict]
    headers: list[str]
    parts: list[dict]
    bytes: int
    sha256: str

    def summary(self):
        ids=[row.get('shipment_id') for row in self.rows]
        return {'rows':len(ids),'unique':len(set(ids)),'parts':self.parts,'bytes':self.bytes,
                'sha256':self.sha256,'has_create_time_column':any(h in self.headers for h in ['Created Time','Create Time','Order Created Time','create_time'])}


def _column(reference):
    result=0
    for char in reference:
        if not char.isalpha():break
        result=result*26+ord(char.upper())-64
    if result<=0:raise ExportIncomplete('Invalid XLSX column reference')
    return result-1


def read_delivery_file(content, *, max_expanded_bytes=128_000_000, max_records=500000):
    """Read every CSV/XLSX part, with shared expansion/record budgets and no extraction."""
    if not isinstance(content,bytes) or not content or len(content)>128_000_000:
        raise ExportIncomplete('Delivery file is empty or exceeds the download budget')
    headers=None;records=[];parts=[];budget=[0]
    def accept(part_headers,rows,label):
        nonlocal headers
        if not part_headers or len(part_headers)!=len(set(part_headers)) or any(not h for h in part_headers) or not FILE_REQUIRED_HEADERS.issubset(part_headers):
            raise ExportIncomplete('Delivery export has missing/duplicate headers')
        mapped=[HEADER_FIELDS[h] for h in part_headers if h in HEADER_FIELDS]
        if len(mapped)!=len(set(mapped)):
            raise ExportIncomplete('Delivery export has ambiguous canonical columns')
        if headers is None:headers=part_headers
        elif headers!=part_headers:raise ExportIncomplete('Delivery export parts have different schemas')
        count=0
        for row in rows:
            if None in row or any(value is None for value in row.values()):raise ExportIncomplete('Delivery CSV row width differs from header')
            normalized={HEADER_FIELDS[h]:str(value).strip() for h,value in row.items() if h in HEADER_FIELDS}
            if not normalized.get('shipment_id'):raise ExportIncomplete('Delivery export has a missing shipment identity')
            records.append(normalized);count+=1
            if len(records)>max_records:raise ExportIncomplete('Delivery export record budget exhausted')
        parts.append({'part_index':len(parts)+1,'format':label,'records':count})
    def xml(blob):
        if b'<!DOCTYPE' in blob.upper() or b'<!ENTITY' in blob.upper():raise ExportIncomplete('XLSX XML entities are forbidden')
        try:return ET.fromstring(blob)
        except ET.ParseError:raise ExportIncomplete('Malformed XLSX XML') from None
    def consume(blob,depth=0):
        if depth>3:raise ExportIncomplete('Delivery archive nesting budget exhausted')
        if not blob.startswith(b'PK'):
            try:text=blob.decode('utf-8-sig',errors='strict')
            except UnicodeDecodeError:raise ExportIncomplete('Delivery CSV must be UTF-8/BOM') from None
            if '\x00' in text or text.lstrip().startswith(('<','{','[')):raise ExportIncomplete('Expected Delivery CSV, received HTML/JSON/binary')
            reader=csv.DictReader(io.StringIO(text,newline=''),strict=True)
            try:accept(reader.fieldnames,reader,'csv')
            except csv.Error:raise ExportIncomplete('Malformed Delivery CSV') from None
            return
        try:archive=zipfile.ZipFile(io.BytesIO(blob))
        except zipfile.BadZipFile:raise ExportIncomplete('Malformed Delivery ZIP/XLSX') from None
        with archive:
            infos=archive.infolist()
            if not infos or len(infos)>1000:raise ExportIncomplete('Delivery archive member budget exhausted')
            names=[i.filename for i in infos]
            if len(names)!=len(set(names)):raise ExportIncomplete('Duplicate ZIP member names')
            for info in infos:
                if info.flag_bits&1 or info.filename.startswith(('/','\\')) or '..' in info.filename.replace('\\','/').split('/'):
                    raise ExportIncomplete('Encrypted or unsafe ZIP member')
                budget[0]+=info.file_size
                if budget[0]>max_expanded_bytes:raise ExportIncomplete('Delivery archive expansion budget exhausted')
            if 'xl/workbook.xml' in names:
                ns={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
                strings=[]
                if 'xl/sharedStrings.xml' in names:
                    strings=[''.join(n.text or '' for n in item.findall('.//m:t',ns)) for item in xml(archive.read('xl/sharedStrings.xml')).findall('m:si',ns)]
                sheets=sorted(n for n in names if n.startswith('xl/worksheets/') and n.endswith('.xml') and '/_rels/' not in n)
                if not sheets:raise ExportIncomplete('Delivery XLSX has no worksheets')
                for name in sheets:
                    sheet=xml(archive.read(name));matrix=[]
                    for row in sheet.findall('.//m:sheetData/m:row',ns):
                        cells={}
                        for cell in row.findall('m:c',ns):
                            if cell.find('m:f',ns) is not None:raise ExportIncomplete('Formula cells are not allowed in Delivery source data')
                            index=_column(cell.get('r',''))
                            if index>512:raise ExportIncomplete('Delivery XLSX column budget exhausted')
                            kind=cell.get('t');value=cell.find('m:v',ns)
                            if kind=='s':
                                try:item=strings[int(value.text)]
                                except (ValueError,IndexError,AttributeError):raise ExportIncomplete('Invalid shared string index') from None
                            elif kind=='inlineStr':item=''.join(n.text or '' for n in cell.findall('.//m:t',ns))
                            else:item=value.text if value is not None and value.text is not None else ''
                            cells[index]=item
                        matrix.append(cells)
                    if not matrix:raise ExportIncomplete('Empty Delivery XLSX worksheet')
                    width=max(matrix[0],default=-1)+1;head=[matrix[0].get(i,'') for i in range(width)]
                    if any(max(row,default=-1)>=width for row in matrix[1:]):raise ExportIncomplete('Delivery XLSX data exceeds header width')
                    accept(head,({h:row.get(i,'') for i,h in enumerate(head)} for row in matrix[1:]),'xlsx')
            else:
                files=[info for info in infos if not info.is_dir()]
                if not files:raise ExportIncomplete('Delivery ZIP has no data parts')
                for info in sorted(files,key=lambda i:i.filename):
                    if not info.filename.lower().endswith(('.csv','.xlsx','.zip')):
                        raise ExportIncomplete('Unqualified non-data member in Delivery ZIP; manifest contract required')
                    consume(archive.read(info),depth+1)
    consume(content)
    return DeliveryFile(records,headers or [],parts,len(content),hashlib.sha256(content).hexdigest())


def created_timestamp(value):
    if isinstance(value,bool) or isinstance(value,float) and not value.is_integer():
        raise ExportIncomplete('Invalid order-created epoch seconds')
    if isinstance(value,(int,float)) or isinstance(value,str) and value.isdigit():
        number=int(value)
        if 946684800<=number<=4102444800:return number
        raise ExportIncomplete('Invalid order-created epoch seconds')
    try:
        stamp=datetime.fromisoformat(str(value).replace('Z','+00:00'))
        if stamp.tzinfo is None:raise ValueError('missing timezone')
        number=int(stamp.timestamp())
        if not 946684800<=number<=4102444800:raise ValueError('out of range')
        return number
    except (TypeError,ValueError,OverflowError):raise ExportIncomplete('Order create_time is absent or not a valid timezone-aware timestamp') from None


def reuse_snapshot_created(rows,snapshot_rows,*,station_id,verified_snapshot_station):
    """Restore only an existing exact-order timestamp, never a task timestamp/window bound."""
    if str(station_id)!=str(verified_snapshot_station):raise ExportIncomplete('Snapshot station provenance differs from export station')
    values={};invalid=set();conflicts=set()
    for row in snapshot_rows:
        sid=str(row.get('shipment_id') or '')
        try:stamp=created_timestamp(row.get('create_time'))
        except ExportIncomplete:invalid.add(sid);continue
        if sid in values and values[sid]!=stamp:conflicts.add(sid)
        values[sid]=stamp
    ids={row['shipment_id'] for row in rows};valid=ids.intersection(values)-conflicts-invalid
    summary={'total_ids':len(ids),'matched_valid':len(valid),'missing':len(ids-set(values)-invalid),
        'invalid':len(ids.intersection(invalid)),'conflicting':len(ids.intersection(conflicts)), 'coverage_100_percent':valid==ids}
    if valid!=ids:return None,summary
    return [{**row,'create_time':values[row['shipment_id']]} for row in rows],summary


def weight_kg(value):
    """Qualified CSV uses dot-decimal kilograms; reject ambiguous separators/units."""
    if not isinstance(value,str) or not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?',value.strip()):
        raise ExportIncomplete('Input Weight(Kg) must be a nonnegative dot-decimal kilogram value')
    try:number=Decimal(value.strip())
    except InvalidOperation:raise ExportIncomplete('Invalid Input Weight(Kg)') from None
    if not number.is_finite() or number>Decimal('1000000'):
        raise ExportIncomplete('Input Weight(Kg) exceeds the accepted numeric range')
    return format(number,'f')


def normalize_delivery_rows(file,*,window,station_id,station_name,created_lookup=None):
    """Owner-approved Received Time basis; create_time may be genuinely absent.

    The window now represents Received Time. Neither task timestamps nor
    Current Station Received Time may substitute for this explicit CSV column.
    """
    rows=[];seen={}
    for source in file.rows:
        row=dict(source)
        if row.get('order_status')!='LMHub_Received':raise ExportIncomplete('Delivery file includes an order outside LMHub_Received')
        if row.get('current_station_name')!=station_name:raise ExportIncomplete('Delivery file includes another current station')
        sid=row['shipment_id']
        try:received=datetime.strptime(row['received_time'],'%Y-%m-%d %H:%M:%S').replace(tzinfo=TZ)
        except (ValueError,KeyError):raise ExportIncomplete('Delivery received timestamp differs from qualified UTC+7 CSV format') from None
        stamp=int(received.timestamp())
        if not window.start<=stamp<window.stop:raise ExportIncomplete('Received Time differs from the export filter window')
        normalized={k:v for k,v in row.items() if k!='current_station_name'}
        # Separate marker selects Delivery-only transform behavior. No fabricated
        # created timestamp and no overwriting the distinct current-station time.
        normalized.update(create_time=created_timestamp(row['create_time']) if row.get('create_time') else None,
            received_time=stamp,input_weight_kg=weight_kg(row.get('input_weight_kg')),
            delivery_time_basis='export_received_time',current_station_id=str(station_id),order_status='1')
        if sid in seen and seen[sid]!=normalized:raise ExportIncomplete('Conflicting Delivery records across export parts')
        if sid not in seen:rows.append(normalized);seen[sid]=normalized
    return rows


class DeliveryAMHubFileClient:
    """Verified filtered-create path; exact poll and anonymous signed download only."""
    def __init__(self,client,*,station_id,condition_template,folder,min_create_interval=30,metrics=None):
        self.client=client;self.station_id=str(station_id);self.template=copy.deepcopy(condition_template);self.folder=Path(folder)
        if type(min_create_interval) not in (int,float) or not 0<=min_create_interval<=300:
            raise ValueError('Bounded sequential create interval required')
        self.min_create_interval=min_create_interval;self.next_create_at=0.0
        self.metrics=metrics
        if self.template.get('task_type')!='export_amhub_forward_order' or self.template.get('operation_station_id')!=int(station_id):
            raise ExportIncomplete('AM_HUB template is not qualified for this station')
        if self.template.get('search_id_list'):
            raise ExportIncomplete('Searched-order template cannot qualify filtered Backlog export')
        self.folder.mkdir(parents=True,exist_ok=True)

    def condition(self,window):
        condition=copy.deepcopy(self.template)
        condition.update(ctime='',received_time=f'{window.start},{window.stop-1}',tracking_status='1',current_station_ids=[int(self.station_id)])
        return condition

    def request_body(self,window):
        return {'tracking_status':'1','received_time':f'{window.start},{window.stop-1}','current_station_ids':[int(self.station_id)]}

    def fetch(self,window,*,journal,job_id,cancelled=lambda:False):
        if cancelled():raise ExportIncomplete('Delivery export cancelled')
        expected=self.condition(window);body=self.request_body(window)
        def span(phase,**values):
            return self.metrics.span(phase,**values) if self.metrics is not None else nullcontext()
        def create():
            # Bypass generic POST retry: a lost response stays uncertain in the journal.
            with span('create_pacing'):
                while time.monotonic()<self.next_create_at:
                    if cancelled():raise ExportIncomplete('Delivery export cancelled before creating a task')
                    time.sleep(min(1,max(0,self.next_create_at-time.monotonic())))
            session=self.client.session()
            # Refresh from the existing shared cookie store without invoking the
            # automatic POST retry path. Never retry an uncertain task creation.
            if hasattr(self.client,'auth'):
                cookies=self.client.auth.cookies()
                session.cookies.clear();session.cookies.update(cookies)
                session.headers['x-csrftoken']=cookies.get('csrftoken','')
            try:
                with span('create_http'):
                    response=requests.Session.request(session,'POST',CREATE_ENDPOINT,json=body,timeout=(10,45),allow_redirects=False)
            except requests.RequestException:raise ExportIncomplete('Delivery create transport uncertain; reconcile intent instead of creating again') from None
            try:
                answer=response.json()
                if isinstance(answer,dict) and response.status_code in (403,429) and answer.get('is_login') is True and answer.get('retcode',answer.get('error')) in (90309999,'90309999'):
                    retry=response.headers.get('Retry-After','')
                    if self.metrics is not None:self.metrics.record('rate_rejection')
                    raise ExportCreateRejected(int(retry) if retry.isdigit() else 60)
                if response.status_code!=200 or answer.get('retcode') not in (0,'0'):
                    raise ExportIncomplete('Delivery create rejected: HTTP '+str(response.status_code))
                identity=answer.get('data',{}).get('task_id')
                if isinstance(identity,str) and identity.isdigit():identity=int(identity)
                if type(identity)is not int or identity<=0:raise ExportIncomplete('Delivery create response lacks an exact task ID')
                return identity
            except ValueError:raise ExportIncomplete('Delivery create returned non-JSON; intent remains uncertain') from None
            finally:
                self.next_create_at=time.monotonic()+self.min_create_interval
                response.close()
        identity=journal.acquire(job_id,export_scope(self.station_id,body),create)
        target=self.folder/f'task-{identity}.download'
        receipt_path=self.folder/f'task-{identity}.receipt.json'
        # A completed exact-task file is immutable within its frozen job plan.
        # Revalidate its checksum/schema/parts on resume without polling SPX.
        if target.exists() and receipt_path.exists():
            try:receipt=json.loads(receipt_path.read_text(encoding='utf-8'))
            except (ValueError,OSError):raise ExportIncomplete('Saved Delivery receipt is invalid') from None
            with span('parse_cached_file',task_id=identity):parsed=read_delivery_file(target.read_bytes())
            if receipt.get('task_id')!=identity or receipt.get('station_id')!=self.station_id or receipt.get('window')!=[window.start,window.stop] or receipt.get('condition_sha256')!=task_condition_fingerprint(expected) or receipt.get('export_status')!=2 or receipt.get('sha256')!=parsed.sha256 or receipt.get('parts')!=parsed.summary()['parts']:
                raise ExportIncomplete('Saved Delivery file/receipt differs from its exact successful task')
            if self.metrics is not None:self.metrics.record('cached_task_reused',task_id=identity)
            return parsed,receipt
        with span('export_wait_observed',task_id=identity):
            task=self.client.wait_for_task(identity,station_id=self.station_id,condition=expected,cancelled=cancelled,**({'metrics':self.metrics} if self.metrics is not None else {}))
        if target.exists():content=target.read_bytes()
        else:
            with span('signed_download',task_id=identity):
                content=self.client.download_export(identity,allowed_hosts=STORAGE_HOSTS,cancelled=cancelled,max_bytes=128_000_000)
            with span('raw_file_checkpoint',task_id=identity):
                pending=target.with_suffix('.pending');pending.write_bytes(content);pending.replace(target)
        with span('parse_file',task_id=identity):parsed=read_delivery_file(content)
        receipt={'task_id':identity,'station_id':self.station_id,'window':[window.start,window.stop],
            'condition_sha256':task_condition_fingerprint(expected),'export_status':task['export_status'],
            'file_record_limit':task.get('file_record_limit'),**parsed.summary(),
            'export_created_at':task.get('ctime'),'export_updated_at':task.get('mtime'),
            'completeness_proven':False,'publication_performed':False}
        # Preserve explicit truncation evidence if the server supplies it.
        for key in ('truncated','is_truncated'):
            if key in task:receipt[key]=task[key]
        pending=receipt_path.with_suffix('.pending');pending.write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8');pending.replace(receipt_path)
        return parsed,receipt


def canonical_received_snapshot(file,receipt,*,window,station_id,station_name,qualified_part_cap=10000):
    """Validate one successful exact-scope file under the parser's fixed budgets.

    Real AM_HUB files of 11,701 and 13,291 rows disproved the assumed 10,000
    physical-part cap. Size alone is not truncation evidence, at any threshold.
    A zero file_record_limit is unknown, not unlimited. Without a qualified
    server total, successful task + complete transport + strict file parsing is
    the available provenance, not independent server-count verification.
    """
    if type(receipt.get('task_id')) is not int or receipt['task_id']<=0 or receipt.get('export_status')!=2 or str(receipt.get('station_id'))!=str(station_id) or receipt.get('window')!=[window.start,window.stop] or receipt.get('sha256')!=file.sha256:
        raise ExportIncomplete('Canonical file differs from its exact successful task and frozen filters')
    if not file.parts or any(type(p.get('records')) is not int or p['records']<0 or p.get('part_index')!=i+1 for i,p in enumerate(file.parts)) or sum(p['records'] for p in file.parts)!=len(file.rows):
        raise ExportIncomplete('Canonical physical-part inventory differs from parsed records')
    for key in ('rows','unique','parts','bytes'):
        if key in receipt and receipt[key]!=file.summary()[key]:
            raise ExportIncomplete('Canonical receipt differs from parsed file inventory')
    if any(receipt.get(key) is True for key in ('truncated','is_truncated')):
        raise ExportIncomplete('Canonical export has explicit truncation evidence')
    limit=receipt.get('file_record_limit')
    if limit is not None and (type(limit) is not int or limit<0):
        raise ExportIncomplete('Canonical task has invalid record-limit metadata')
    if limit and (len(file.rows)>=limit or any(p['records']>=limit for p in file.parts)):
        raise ExportIncomplete('Canonical export reaches an explicit server record limit')
    records=normalize_delivery_rows(file,window=window,station_id=station_id,station_name=station_name)
    return records,{'task_id':receipt['task_id'],'physical_rows':len(file.rows),'unique_rows':len(records),'parts':len(file.parts),
        'part_cap':None,'former_assumed_part_cap':qualified_part_cap,'assumed_part_cap_disproved':True,'sha256':file.sha256,
        'proof':'successful exact-scope export, checksummed complete file, all physical parts/records strictly parsed within fixed budgets',
        'evidence_limitation':'No independent server total or task-bound part manifest is available; successful-file provenance is not a server-total proof',
        'independent_server_count_available':False,'file_record_limit_zero_treated_as_unlimited':False,
        'source_time_basis':'Received Time','source_export_created_at':receipt.get('export_created_at'),'source_export_updated_at':receipt.get('export_updated_at')}
