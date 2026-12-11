const fs=require('node:fs'),crypto=require('node:crypto'),assert=require('node:assert/strict');
const {api,evidence,connection}=require('./inspect.cjs');
const target='0544d6db-2b61-470a-8f13-3cb232d629e6',resource='d1/database/92e91228-9558-41c9-8f13-b8b8fc2926f3/query';
async function q(sql,params=[]){return(await api(resource,{sql,params}))[0].results;}
const summarize=body=>{const raw=body.map(r=>r.body).join(''),rows=JSON.parse(raw);return{checksum:crypto.createHash('sha256').update(raw).digest('hex'),bytes:Buffer.byteLength(raw),parts:body.length,rows:rows.length,unique_tracking:new Set(rows.map(r=>r.tracking_id)).size,fields:rows.length?Object.keys(rows[0]).length:0,snapshots:rows.reduce((a,r)=>{a[r.snapshot_id]=(a[r.snapshot_id]||0)+1;return a;},{}),stations:[...new Set(rows.map(r=>r.station_id??r.hub_id??null))]};};
async function main(){const db=connection();await db.connect();const out={at:new Date().toISOString(),job:target,read_only:true};try{
const p=(await db.query('SELECT seq,request_id,source_checksum,source_count,source_bytes,parts,state,cloudflare_at,input FROM ops_private.pickup_dual_publications WHERE job_id=$1',[target])).rows[0];out.publication={...p,input:{snapshot:p.input.snapshot,at:p.input.at,areas:p.input.areas}};
out.job=(await db.query('SELECT id,status,phase,message,report_date,retry_count,retry_not_before,requested_at,finished_at FROM public.data_source_jobs WHERE id=$1',[target])).rows[0];
out.receipt=(await db.query('SELECT public.pickup_dual_status($1) r',[target])).rows[0].r;
out.target_receipt=(await q('SELECT * FROM pu_receipts WHERE seq=?',[Number(p.seq)]))[0];
out.progress=(await q('SELECT * FROM pu_progress WHERE request_id=?',[target]))[0];
if(out.target_receipt){const source=(await db.query('SELECT part,body FROM ops_private.pickup_dual_chunks WHERE request_id=$1 ORDER BY part',[target])).rows;out.source=summarize(source);const pages=[];for(let start=0;start<p.parts;start+=64)pages.push(start);const results=Array(pages.length);let i=0;await Promise.all(Array.from({length:4},async()=>{for(;;){const index=i++;if(index>=pages.length)break;results[index]=await q('SELECT part,body FROM pu_chunks WHERE version=? AND part>=? ORDER BY part LIMIT 64',[p.source_checksum,pages[index]]);}}));const chunks=results.flat();assert(chunks.every((r,i)=>r.part===i));out.cloudflare=summarize(chunks);assert.deepEqual(out.cloudflare,out.source);assert.equal(out.source.checksum,p.source_checksum);assert.equal(out.source.rows,p.source_count);assert.equal(out.source.bytes,p.source_bytes);assert.equal(out.source.unique_tracking,p.source_count);assert.equal(out.target_receipt.request_id,target);assert.equal(out.target_receipt.version,p.source_checksum);out.all_match=true;}
out.live_source=(await db.query("SELECT count(*)::int rows,count(DISTINCT tracking_id)::int unique_tracking,max(snapshot_at)::text latest_snapshot FROM public.pickup_48h_no_api2")).rows[0];
out.http=evidence.http;fs.writeFileSync(__dirname+'/readback.json',JSON.stringify(out,null,2));console.log(JSON.stringify(out,null,2));
}finally{await db.end();}}
main().catch(e=>{console.error(e.code||e.message);process.exitCode=1;});
