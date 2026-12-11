// Read-only production catalog/statistics and SELECT plans. Never executes publication.
const fs=require('node:fs'),crypto=require('node:crypto');
const workspace='C:/Users/SPXVN19681/orca/workspaces/sdd-performance-project/fusilier';
for(const name of ['.env.local','.env']){try{process.loadEnvFile('C:/code/sdd-performance-project/'+name);}catch{}}
const {connection}=require(workspace+'/scripts/rider-cdc-bridge.cjs');
const sha=s=>crypto.createHash('sha256').update(s).digest('hex');
async function main(){
 if(new URL(process.env.NEXT_PUBLIC_SUPABASE_URL).hostname!=='pfqqxaflhefprilkotlu.supabase.co')throw Error('WRONG_PRIMARY');
 const db=connection();await db.connect();
 const out={checked_at:new Date().toISOString(),read_only:true,publication_executed:false};
 try{
  await db.query('BEGIN READ ONLY');await db.query("SET LOCAL statement_timeout='15s'; SET LOCAL lock_timeout='1s'");
  const routines=(await db.query("SELECT p.oid::regprocedure::text signature,pg_get_functiondef(p.oid) definition FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname IN('public','ops_private') AND p.proname IN('publish_sdd_delivery_inventory','publish_sdd_delivery_compact','di_legacy_publish6','di_legacy_publish7','di_publish') AND p.prokind='f' ORDER BY 1")).rows;
  out.routines=routines.map(r=>({...r,sha256:sha(r.definition)}));
  out.indexes=(await db.query("SELECT indexname,indexdef FROM pg_indexes WHERE schemaname='public' AND tablename='lmhub_inventory_rows'")).rows;
  out.triggers=(await db.query("SELECT tgname,pg_get_triggerdef(oid) definition FROM pg_trigger WHERE tgrelid='public.lmhub_inventory_rows'::regclass AND NOT tgisinternal")).rows;
  out.audit_definition=(await db.query("SELECT pg_get_functiondef('ops_private.audit_user_change()'::regprocedure) definition")).rows;
  out.function_stats=(await db.query("SELECT schemaname,funcname,calls,total_time,self_time FROM pg_stat_user_functions WHERE funcname IN('audit_user_change','publish_sdd_delivery_inventory','publish_sdd_delivery_compact')")).rows;
  const rows=(await db.query('SELECT shipment_id,create_time,received_time,report_date,ward,district,area,zone_id,order_type,cot_group,input_weight_kg::text input_weight_kg FROM public.lmhub_inventory_rows LIMIT 20000')).rows;
  const groups=[],records=[],indices=new Map();
  for(const r of rows){const g=[r.report_date,r.ward,r.district,r.area,r.zone_id,r.order_type,r.cot_group],key=JSON.stringify(g);if(!indices.has(key)){indices.set(key,groups.length);groups.push(g);}records.push([r.shipment_id,r.create_time,r.received_time,indices.get(key),r.input_weight_kg]);}
  out.compact_shape={records:records.length,groups:groups.length,encoded_bytes:Buffer.byteLength(JSON.stringify({records,groups}))};
  out.expansion_plan=(await db.query(`EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) SELECT coalesce(jsonb_agg(jsonb_build_object(
  'shipment_id',r->>0,'create_time',r->>1,'received_time',r->>2,'input_weight_kg',r->4,
  'report_date',g->>0,'ward',g->>1,'district',g->>2,'area',g->>3,
  'zone_id',g->>4,'order_type',g->>5,'cot_group',g->>6,'status','LMHub_Received')),'[]'::jsonb)
  FROM jsonb_array_elements($1::jsonb) r CROSS JOIN LATERAL (SELECT $2::jsonb->((r->>3)::int) AS g) d`,[JSON.stringify(records),JSON.stringify(groups)])).rows;
  out.active_delivery=(await db.query("SELECT id,status,phase FROM public.data_source_jobs WHERE source_id='delivery_inventory' AND status IN('QUEUED','RUNNING','CANCEL_REQUESTED')")).rows;
  out.table_stats=(await db.query("SELECT n_live_tup,n_dead_tup,last_analyze,last_autoanalyze FROM pg_stat_user_tables WHERE schemaname='public' AND relname='lmhub_inventory_rows'")).rows;
  out.scan_plan=(await db.query("EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) SELECT count(*) FROM public.lmhub_inventory_rows WHERE area=ANY(ARRAY['KV1','KV2','KV3','KV4','KV5']) AND snapshot_id <> '1e91d0f0-36f9-4425-9629-c3012c8f57a3'")).rows;
  await db.query('SAVEPOINT stats');
  try{out.pg_stat_statements=(await db.query("SELECT calls,mean_exec_time,total_exec_time,rows,left(query,300) query FROM pg_stat_statements WHERE query ILIKE '%publish_sdd_delivery%' ORDER BY total_exec_time DESC LIMIT 8")).rows;}catch(e){out.pg_stat_statements_unavailable=e.code;await db.query('ROLLBACK TO SAVEPOINT stats');}
  await db.query('ROLLBACK');
  fs.writeFileSync(__dirname+'/overhead-catalog.json',JSON.stringify(out,null,2));
  console.log(JSON.stringify({read_only:true,routines:out.routines.map(r=>({signature:r.signature,sha256:r.sha256})),triggers:out.triggers.length,active_delivery:out.active_delivery,stats:out.pg_stat_statements||out.pg_stat_statements_unavailable}));
 }finally{await db.end();}
}
main().catch(e=>{console.error(JSON.stringify({error:'Read-only overhead inspection failed',code:e.code||e.name}));process.exitCode=1;});
