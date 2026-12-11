-- REVIEW ONLY: stop export producer first; restore exact routines, retain additive weight column/data.
BEGIN;
SET LOCAL lock_timeout='5s';
DO $guard$ BEGIN
IF encode(sha256(convert_to(pg_get_functiondef('public.publish_sdd_delivery_inventory(uuid,text,text,timestamp with time zone,jsonb,text[])'::regprocedure),'UTF8')),'hex') <> 'c1ec8ea1f35fd14bbe1976baec395e4ae122771f348184b9e6a091fa973edde0' THEN RAISE EXCEPTION 'DELIVERY_WEIGHT_ROLLBACK_BASELINE_CHANGED'; END IF;
IF encode(sha256(convert_to(pg_get_functiondef('public.read_delivery_backlog_live(text)'::regprocedure),'UTF8')),'hex') <> '3d2d1636eb26de4a7dde43ca62fbdf5899cddcde24e6d5f3cb084ce960bbb6d5' THEN RAISE EXCEPTION 'DELIVERY_WEIGHT_ROLLBACK_BASELINE_CHANGED'; END IF;
IF encode(sha256(convert_to(pg_get_functiondef('public.publish_sdd_delivery_compact(uuid,text,text,timestamp with time zone,jsonb,jsonb,text[],boolean)'::regprocedure),'UTF8')),'hex') <> '637984c4b6fd9a6d72b5570e4b2fc2f893974ef8b47cf43658bbcff888c016ed' THEN RAISE EXCEPTION 'DELIVERY_WEIGHT_ROLLBACK_BASELINE_CHANGED'; END IF;
END $guard$;
CREATE OR REPLACE FUNCTION public.publish_sdd_delivery_inventory(p_job_id uuid, p_worker_id text, p_snapshot_id text, p_snapshot_at timestamp with time zone, p_rows jsonb, p_areas text[])
 RETURNS integer
 LANGUAGE plpgsql
 SET search_path TO ''
 SET statement_timeout TO '60s'
 SET work_mem TO '16MB'
AS $function$
declare job public.lmhub_fetch_jobs; row_total integer;
begin
  perform pg_catalog.pg_advisory_xact_lock(734291, 12);
  select * into job from public.lmhub_fetch_jobs where id=p_job_id for update;
  if job.worker_id is distinct from p_worker_id then raise exception 'Delivery job ownership lost'; end if;
  -- A network retry after a committed response must not publish twice.
  if job.status='DONE' and job.snapshot_id=p_snapshot_id then return job.row_count; end if;
  if job.status is distinct from 'RUNNING' or job.updated_at < now()-interval '5 minutes' then
    raise exception 'Delivery job is not running or lease expired';
  end if;
  if p_snapshot_id is null or trim(p_snapshot_id)='' or p_snapshot_at is null
    or p_snapshot_at > now()+interval '1 minute' then raise exception 'Invalid snapshot'; end if;
  if p_areas is null or cardinality(p_areas)=0
    or not p_areas <@ array['KV1','KV2','KV3','KV4','KV5']::text[] then raise exception 'Invalid area scope'; end if;
  if jsonb_typeof(p_rows) is distinct from 'array' then raise exception 'Expected inventory array'; end if;
  row_total := jsonb_array_length(p_rows);
  if row_total=0 then raise exception 'Empty snapshot: retaining previous inventory'; end if;
  if exists(select 1 from jsonb_to_recordset(p_rows) as r(shipment_id text,received_time timestamptz,area text,status text)
    where nullif(trim(r.shipment_id),'') is null or r.received_time is null
      or r.area is null or not r.area=any(p_areas) or r.status is distinct from 'LMHub_Received') then
    raise exception 'Invalid inventory row';
  end if;
  -- Sort only shipment IDs, not full JSON order objects (which spill to disk).
  if (select count(distinct r.shipment_id) from jsonb_to_recordset(p_rows) as r(shipment_id text)) <> row_total then
    raise exception 'Duplicate inventory shipment';
  end if;
  insert into public.lmhub_inventory_rows(snapshot_id,snapshot_at,shipment_id,create_time,received_time,
    report_date,ward,district,area,zone_id,status,order_type,cot_group)
  select p_snapshot_id,p_snapshot_at,r.shipment_id,r.create_time,r.received_time,r.report_date,
    coalesce(r.ward,''),coalesce(r.district,''),r.area,coalesce(r.zone_id,''),r.status,
    coalesce(r.order_type,''),coalesce(r.cot_group,'')
  from jsonb_to_recordset(p_rows) as r(shipment_id text,create_time timestamptz,received_time timestamptz,
    report_date date,ward text,district text,area text,zone_id text,status text,order_type text,cot_group text);
  delete from public.lmhub_inventory_rows where area=any(p_areas) and snapshot_id<>p_snapshot_id;
  update public.lmhub_fetch_jobs set status='DONE',snapshot_id=p_snapshot_id,row_count=row_total,
    message='Delivery · '||row_total||' đơn · snapshot '||p_snapshot_id,error_message=null,
    finished_at=clock_timestamp(),updated_at=clock_timestamp() where id=p_job_id;
  return row_total;
end;
$function$
;
CREATE OR REPLACE FUNCTION public.read_delivery_backlog_live(p_known_snapshot text)
 RETURNS jsonb
 LANGUAGE sql
 STABLE
 SET search_path TO 'pg_catalog'
 SET statement_timeout TO '25s'
AS $function$
  with head as (
    select snapshot_id,snapshot_at from public.lmhub_inventory_rows
    where area in ('KV1','KV2','KV3','KV4','KV5')
    order by snapshot_at desc limit 1
  )
  select jsonb_build_object('snapshotId',head.snapshot_id,'snapshotAt',head.snapshot_at,
    'rows',(select jsonb_agg(to_jsonb(r) order by r.shipment_id) from (
      select snapshot_id,snapshot_at,shipment_id,received_time,ward,district,area,zone_id,status,order_type,cot_group
      from public.lmhub_inventory_rows
      where snapshot_id=head.snapshot_id and area in ('KV1','KV2','KV3','KV4','KV5')
    ) r))
  from head where head.snapshot_id::text is distinct from p_known_snapshot;
$function$
;
CREATE OR REPLACE FUNCTION public.publish_sdd_delivery_compact(p_job_id uuid, p_worker_id text, p_snapshot_id text, p_snapshot_at timestamp with time zone, p_records jsonb, p_groups jsonb, p_areas text[], p_complete boolean DEFAULT false)
 RETURNS integer
 LANGUAGE plpgsql
 SET search_path TO 'pg_catalog'
 SET statement_timeout TO '60s'
 SET work_mem TO '16MB'
AS $function$
declare expanded jsonb;
begin
 if jsonb_typeof(p_records) is distinct from 'array' or jsonb_typeof(p_groups) is distinct from 'array' then raise exception 'Invalid compact arrays'; end if;
 if exists(select 1 from jsonb_array_elements(p_groups) g where case when jsonb_typeof(g)<>'array' then true else jsonb_array_length(g)<>7 end) then raise exception 'Invalid compact group'; end if;
 if exists(select 1 from jsonb_array_elements(p_records) r where case when jsonb_typeof(r)<>'array' then true when jsonb_array_length(r)<>4 then true else
   jsonb_typeof(r->3) is distinct from 'number' or (r->>3)!~'^[0-9]+$' end) then raise exception 'Invalid compact record'; end if;
 if exists(select 1 from jsonb_array_elements(p_records) r where (r->>3)::numeric>=jsonb_array_length(p_groups)) then raise exception 'Invalid compact group reference'; end if;
 select coalesce(jsonb_agg(jsonb_build_object(
  'shipment_id',r->>0,'create_time',r->>1,'received_time',r->>2,
  'report_date',g->>0,'ward',g->>1,'district',g->>2,'area',g->>3,
  'zone_id',g->>4,'order_type',g->>5,'cot_group',g->>6,'status','LMHub_Received')),'[]'::jsonb)
 into expanded from jsonb_array_elements(p_records) r cross join lateral (select p_groups->((r->>3)::int) as g) d;
 return public.publish_sdd_delivery_inventory(p_job_id,p_worker_id,p_snapshot_id,p_snapshot_at,expanded,p_areas,p_complete);
end $function$
;
COMMIT;
