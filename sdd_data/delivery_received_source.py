"""Delivery-only pure export integration; an absent/disabled qualification keeps rollback.

No tracking enrichment, address/product requests, Google calls or scheduler.
Each publication is scoped to its source job and a frozen Received Time range.
"""
from datetime import datetime,timedelta
import csv
import json
import os
from pathlib import Path
import time

from .delivery_export import CreateWindow,ExportIncomplete,ExportSlice,collect_delivery_exports,task_condition_fingerprint
from .delivery_export_checkpoint import ExportWindowCheckpoint
from .delivery_export_files import DeliveryAMHubFileClient,DeliveryExportTaskJournal,ExportCreateRejected,ExportCreateCooldown,normalize_delivery_rows,canonical_received_snapshot
from .spx_export import SpxExportClient
from .transform import TZ,coverage_map
from .delivery_export_metrics import ExportMetrics,TimedCheckpoint

CHECKPOINT_FIELDS={'shipment_id','create_time','received_time','input_weight_kg','delivery_time_basis','current_station_received_time','current_station_id','order_status','driver_id','driver_name','pickup_station_name','zone_id','receiver_ward_name','receiver_district_name'}


def received_export_config(root):
    path=Path(root)/'data'/'delivery-received-export.json'
    if not path.exists():return None
    try:config=json.loads(path.read_text(encoding='utf-8'))
    except (ValueError,OSError):raise ExportIncomplete('Delivery received-export configuration is invalid') from None
    if config.get('enabled') is not True:return None
    if config.get('qualified') is not True or config.get('time_field')!='received_time' or config.get('timezone')!='Asia/Ho_Chi_Minh' or config.get('initial_windows')!=10:
        raise ExportIncomplete('Delivery Received Time export is enabled without complete qualification')
    if config.get('collection_mode','api_windows') not in ('api_windows','canonical_local_windows'):
        raise ExportIncomplete('Unknown Delivery export collection mode')
    for key in ['boundary_sha256','schema_sha256','completeness_sha256']:
        value=config.get(key)
        if not isinstance(value,str) or len(value)!=64 or any(c not in '0123456789abcdef' for c in value):
            raise ExportIncomplete('Delivery received-export qualification evidence is missing')
    return config


def prepare_received_inventory(settings,*,root,publication_job_id,lookback_days=14,stop_event=None):
    from .delivery_inventory import build_inventory
    config=received_export_config(root)
    if config is None:raise ExportIncomplete('Received-export reader is not selected')
    if not publication_job_id or str(config.get('station_id'))!=str(settings.station_id):
        raise ExportIncomplete('Received-export requires the owning source job and qualified station')
    cancelled=stop_event.is_set if stop_event is not None else lambda:False
    if cancelled():raise ExportIncomplete('Delivery export cancelled')
    # Reuse only the existing Coverage mapping. This pure-export path never
    # calls the tracking/ward-catalog/Google enrichment flows.
    coverage_path=Path(root)/'data'/f'coverage-sa-{settings.station_id}.json'
    try:cached=json.loads(coverage_path.read_text(encoding='utf-8'));mapping=coverage_map(cached['values'])
    except (OSError,ValueError,KeyError,TypeError):raise ExportIncomplete('Existing Coverage SA cache is required; no automatic Google fallback in pure export') from None
    if cached.get('source') and str(cached['source'][0])!=str(settings.station_id):
        raise ExportIncomplete('Coverage cache station differs from the qualified export station')
    alias=settings.coverage_alias_file
    if alias and alias.is_file():
        with alias.open(encoding='utf-8-sig',newline='') as handle:mapping.update(coverage_map(list(csv.reader(handle))))
    private=Path(os.environ.get('LOCALAPPDATA',str(Path(root)/'data')))/'SDD'/'delivery-received-export'
    private.mkdir(parents=True,exist_ok=True)
    job_folder=private/task_condition_fingerprint({'job':str(publication_job_id)})
    job_folder.mkdir(exist_ok=True);plan_file=job_folder/'plan.json'
    metrics=ExportMetrics(job_folder)
    if plan_file.exists():plan=json.loads(plan_file.read_text(encoding='utf-8'))
    else:
        now=datetime.now(TZ);plan={'start':int((now-timedelta(days=lookback_days)).timestamp()),'stop':int(now.timestamp())-1,'lookback_days':lookback_days,'config_sha256':task_condition_fingerprint(config)}
        pending=plan_file.with_suffix('.pending');pending.write_text(json.dumps(plan),encoding='utf-8');pending.replace(plan_file)
    if plan['lookback_days']!=lookback_days or plan['config_sha256']!=task_condition_fingerprint(config):
        raise ExportIncomplete('Publication scope changed; do not mix old export checkpoints')
    window=CreateWindow(plan['start'],plan['stop']);client=SpxExportClient(settings)
    journal=DeliveryExportTaskJournal(job_folder/'tasks.sqlite',max_rejections=3)
    checkpoint=TimedCheckpoint(ExportWindowCheckpoint(job_folder/'rows.sqlite',job_id=str(publication_job_id),scope=task_condition_fingerprint(plan),allowed_fields=CHECKPOINT_FIELDS),metrics)
    began=time.monotonic()
    try:
        adapter=DeliveryAMHubFileClient(client,station_id=settings.station_id,condition_template=config['condition_template'],folder=job_folder,metrics=metrics)
        def file_for(part,purpose):
            for backoff in range(8):
                if cancelled():raise ExportIncomplete('Delivery export cancelled during backoff')
                try:return adapter.fetch(part,journal=journal,job_id=str(publication_job_id)+purpose,cancelled=cancelled)
                except (ExportCreateRejected,ExportCreateCooldown) as error:
                    # Local policy fallback60s; honor a longer bounded Retry-After.
                    with metrics.span('rate_backoff',retry_after=error.retry_after):
                        deadline=time.monotonic()+error.retry_after+1
                        while time.monotonic()<deadline:
                            if cancelled():raise ExportIncomplete('Delivery export cancelled during backoff')
                            time.sleep(min(1,max(0,deadline-time.monotonic())))
            raise ExportIncomplete('Bounded rate/cooldown retry budget exhausted; old snapshot retained')
        mode=config.get('collection_mode','api_windows')
        parent,parent_receipt=file_for(window,'-canonical' if mode=='canonical_local_windows' else '-reference')
        if task_condition_fingerprint(parent.headers)!=config['schema_sha256']:
            raise ExportIncomplete('Delivery file header schema differs from its qualified contract')
        if mode=='api_windows':
            with metrics.span('normalize_reference'):
                normalize_delivery_rows(parent,window=window,station_id=settings.station_id,station_name=config['station_name'])
        if mode=='canonical_local_windows':
            # Alternative prepared for an explicit coordinator decision. Ten
            # local time windows from one atomic full-window file are never
            # represented as ten SPX API task creations.
            with metrics.span('validate_canonical'):
                canonical,canonical_proof=canonical_received_snapshot(parent,parent_receipt,window=window,station_id=settings.station_id,station_name=config['station_name'])
        def fetch(part):
            if mode=='canonical_local_windows':
                rows=[row for row in canonical if part.start<=row['received_time']<part.stop]
                return ExportSlice(rows,len(rows),parent_receipt['task_id'])
            file,receipt=file_for(part,'-parts')
            rows=normalize_delivery_rows(file,window=part,station_id=settings.station_id,station_name=config['station_name'])
            capped=any(p['records']>=10000 for p in file.parts)
            return ExportSlice(rows,len(rows),receipt['task_id'],capped)
        with metrics.span('collect_windows',mode=mode):
            orders,fetch_stats=collect_delivery_exports(window,fetch,initial_parts=10,checkpoint=checkpoint,cancelled=cancelled,time_field='received_time',row_cap=None if mode=='canonical_local_windows' else 10000,expected_unique=len(canonical) if mode=='canonical_local_windows' else None)
        if cancelled():raise ExportIncomplete('Delivery export cancelled before final validation')
        # The ten tasks are observations at different times. Publish only one
        # final exact-scope export, never a union misrepresented as atomic.
        if mode=='api_windows':
            final,final_receipt=file_for(window,'-canonical')
            canonical,canonical_proof=canonical_received_snapshot(final,final_receipt,window=window,station_id=settings.station_id,station_name=config['station_name'])
            if task_condition_fingerprint(final.headers)!=config['schema_sha256']:
                raise ExportIncomplete('Canonical export schema differs from qualification')
        union={r['shipment_id']:r for r in orders};latest={r['shipment_id']:r for r in canonical}
        skew={'collection_unique':len(union),'canonical_unique':len(latest),'arrived_since_collection':len(set(latest)-set(union)),'removed_since_collection':len(set(union)-set(latest)),'changed_common':sum(union[k]!=latest[k] for k in set(union)&set(latest))}
        orders=canonical
        with metrics.span('transform_inventory'):
            rows,stats=build_inventory(orders,mapping,settings.areas,export_received_time=True)
        actual_tasks=journal.db.execute('SELECT count(DISTINCT task_id) FROM export_tasks WHERE task_id IS NOT NULL').fetchone()[0]
        stats.update(source_complete=True,reader='received_export',collection_mode=mode,actual_export_tasks=actual_tasks,reference_task=parent_receipt['task_id'],canonical=canonical_proof,temporal_skew=skew,fetch=fetch_stats,time_field='received_time',input_weight_unit='kg',source_window=[window.start,window.stop],coverage_cached_at=cached.get('saved_at'),prepare_seconds=round(time.monotonic()-began,3))
        metrics.record('prepared',included=len(rows),actual_export_tasks=actual_tasks)
        stats['timing']=metrics.summary()
        (job_folder/'prepared.json').write_text(json.dumps({'stats':stats,'records':rows},ensure_ascii=False,separators=(',',':')),encoding='utf-8')
        return rows,stats
    finally:
        checkpoint.close();journal.close();client.close()
        metrics.record('attempt_closed')
