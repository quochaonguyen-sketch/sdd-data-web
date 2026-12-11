const fs=require('node:fs'),path=require('node:path');
const web='C:/Users/SPXVN19681/orca/workspaces/sdd-performance-project/fusilier';
for(const file of ['.env','.env.local']){const p=path.join(web,file);if(fs.existsSync(p))for(const line of fs.readFileSync(p,'utf8').split(/\r?\n/)){const m=line.match(/^([A-Z0-9_]+)=(.*)$/);if(m&&!process.env[m[1]])process.env[m[1]]=m[2].replace(/^['"]|['"]$/g,'');}}
const {connection}=require(web+'/scripts/rider-cdc-bridge.cjs'),{token}=require(web+'/scripts/rider-cloudflare-snapshot.cjs');
const evidence={at:new Date().toISOString(),http:[]};
async function api(resource,body){const r=await fetch('https://api.cloudflare.com/client/v4/accounts/94ee40eedc238e768a54824a4ce9e67d/'+resource,{method:body?'POST':'GET',headers:{Authorization:'Bearer '+token(),'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined,signal:AbortSignal.timeout(45000)});const b=await r.json();evidence.http.push({resource:resource.split('/').slice(0,3).join('/'),status:r.status,cf_ray:r.headers.get('cf-ray'),success:b.success,errors:b.errors});if(!r.ok||!b.success)throw Error('CF_'+r.status);return b.result;}
async function main(){const db=connection();await db.connect();try{
evidence.publications=(await db.query("SELECT seq::text,request_id::text,job_id::text,digest,source_checksum,source_count,source_bytes,parts,state,attempts,last_error,next_attempt_at::text,accepted_at::text,cloudflare_at::text,compacted FROM ops_private.pickup_dual_publications ORDER BY seq DESC LIMIT 14")).rows;
evidence.jobs=(await db.query("SELECT to_jsonb(j) detail FROM public.data_source_jobs j WHERE source_id='pickup_inventory' ORDER BY requested_at DESC LIMIT 3")).rows;
evidence.locks=(await db.query("SELECT classid,objid,granted FROM pg_locks WHERE locktype='advisory' AND classid=72537 AND objid=3")).rows;
for(const table of ['pu_head','pu_receipts','pu_progress','pu_runs','pu_versions']){try{evidence[table]=(await api('d1/database/92e91228-9558-41c9-8f13-b8b8fc2926f3/query',{sql:'SELECT * FROM '+table+(table==='pu_receipts'?' ORDER BY seq DESC LIMIT 14':''),params:[]}))[0].results;}catch(e){evidence[table]={error:e.message};}}
evidence.worker={};for(const resource of ['deployments','settings','schedules']){try{const v=await api('workers/scripts/sdd-pickup-dual-sync/'+resource);evidence.worker[resource]=resource==='settings'?{bindings:v.bindings.filter(b=>['plain_text','d1','hyperdrive'].includes(b.type))}:v;}catch(e){evidence.worker[resource]={error:e.message};}}
}finally{await db.end();}fs.writeFileSync(__dirname+'/initial.json',JSON.stringify(evidence,null,2));console.log(JSON.stringify(evidence,null,2));}
module.exports={api,evidence,connection,web};
if(require.main===module)main().catch(e=>{console.error(e.code||e.message);process.exitCode=1;});
