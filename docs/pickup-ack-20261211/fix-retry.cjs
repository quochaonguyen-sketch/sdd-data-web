// Scope: only Pickup receipt polling. No business writes or success-state shortcuts.
const fs=require('node:fs'),crypto=require('node:crypto'),assert=require('node:assert/strict');
const web='C:/Users/SPXVN19681/orca/workspaces/sdd-performance-project/fusilier';
const {connection}=require(web+'/scripts/rider-cdc-bridge.cjs');
const hash=s=>crypto.createHash('sha256').update(s).digest('hex');
const signature='ops_private.pickup_dual_finish(uuid,text,text)';
const old='wait_seconds:=least(900,60*(1 << least(j.retry_count,4)::integer));';
const replacement='wait_seconds:=60; -- Receipt polling: bounded staging is not a failed business attempt.';
async function definition(db){return(await db.query('SELECT pg_get_functiondef($1::regprocedure) d',[signature])).rows[0].d;}
async function main(){const db=connection();await db.connect();const out={at:new Date().toISOString(),tests:[],production_business_fixture_writes:0};try{
const before=await definition(db);
if(before.includes(replacement)){
 const saved=JSON.parse(fs.readFileSync(__dirname+'/retry-fix-result.json'));assert.equal(hash(before),saved.after_sha256,'Unexpected edited helper');console.log(JSON.stringify({already_applied:true,helper_sha256:hash(before),production_mutations:0}));return;
}
assert.equal(before.split(old).length,2,'Unexpected live helper; refuse patch');const after=before.replace(old,replacement);
fs.writeFileSync(__dirname+'/before/pickup_dual_finish.sql',before);fs.writeFileSync(__dirname+'/pickup_dual_finish.sql',after);out.before_sha256=hash(before);out.after_sha256=hash(after);
const schema='pickup_ack_test_'+crypto.randomUUID().replaceAll('-','');
await db.query('BEGIN');try{
await db.query('CREATE SCHEMA '+schema);
await db.query(`CREATE TABLE ${schema}.data_source_jobs(LIKE public.data_source_jobs INCLUDING ALL); CREATE TABLE ${schema}.pickup_dual_publications(LIKE ops_private.pickup_dual_publications INCLUDING ALL)`);
await db.query(`CREATE FUNCTION ${schema}.pickup_dual_finish_legacy(p_job uuid,p_worker text,p_status text) RETURNS boolean LANGUAGE plpgsql AS $$BEGIN UPDATE ${schema}.data_source_jobs SET status=p_status WHERE id=p_job AND worker_id=p_worker; RETURN FOUND;END$$`);
await db.query(after.replaceAll('ops_private.',schema+'.').replaceAll('public.',schema+'.'));
const id=crypto.randomUUID();await db.query(`INSERT INTO ${schema}.data_source_jobs(id,source_id,report_date,status,phase,worker_id,lease_until,retry_count) VALUES($1,'pickup_inventory',current_date,'RUNNING','publishing','fixture',now()+interval '5 minutes',9)`,[id]);
await db.query('SAVEPOINT deny');await assert.rejects(db.query(`SELECT ${schema}.pickup_dual_finish($1,'fixture','SUCCEEDED')`,[id]),e=>e.code==='55000');await db.query('ROLLBACK TO SAVEPOINT deny');out.tests.push('no_source_receipt_denies_success');
await db.query(`INSERT INTO ${schema}.pickup_dual_publications(request_id,job_id,digest,input,result,source_checksum,source_count,source_bytes,parts) VALUES($1,$1,'fixture','{}',1,'fixture',1,2,1)`,[id]);
await db.query(`SELECT ${schema}.pickup_dual_finish($1,'fixture','SUCCEEDED')`,[id]);
let r=(await db.query(`SELECT status,retry_count,extract(epoch from retry_not_before-clock_timestamp())::float wait FROM ${schema}.data_source_jobs WHERE id=$1`,[id])).rows[0];assert.equal(r.status,'QUEUED');assert.equal(Number(r.retry_count),10);assert(r.wait>55&&r.wait<=60);out.tests.push('pending_target_keeps_same_job_queued_and_bounds_poll_to_60_seconds_after_many_retries');
await db.query(`UPDATE ${schema}.data_source_jobs SET status='RUNNING',worker_id='fixture' WHERE id=$1`,[id]);await db.query(`UPDATE ${schema}.pickup_dual_publications SET state='complete' WHERE job_id=$1`,[id]);
await db.query(`SELECT ${schema}.pickup_dual_finish($1,'fixture','SUCCEEDED')`,[id]);assert.equal((await db.query(`SELECT status FROM ${schema}.data_source_jobs WHERE id=$1`,[id])).rows[0].status,'QUEUED');out.tests.push('complete_without_cloudflare_ack_still_queued');
await db.query(`UPDATE ${schema}.data_source_jobs SET status='RUNNING',worker_id='fixture' WHERE id=$1`,[id]);await db.query(`UPDATE ${schema}.pickup_dual_publications SET cloudflare_at=now() WHERE job_id=$1`,[id]);await db.query(`SELECT ${schema}.pickup_dual_finish($1,'fixture','SUCCEEDED')`,[id]);assert.equal((await db.query(`SELECT status FROM ${schema}.data_source_jobs WHERE id=$1`,[id])).rows[0].status,'SUCCEEDED');out.tests.push('both_receipts_delegate_existing_success_path');
}finally{await db.query('ROLLBACK');}assert.equal((await db.query('SELECT to_regnamespace($1) n',[schema])).rows[0].n,null);out.isolated_test_cleanup_verified=true;
if(process.argv.includes('--apply')){await db.query('BEGIN');try{await db.query("SET LOCAL lock_timeout='5s'; SELECT pg_advisory_xact_lock(948251,11)");assert.equal(hash(await definition(db)),out.before_sha256,'Concurrent helper edit');await db.query(after);assert.equal(hash(await definition(db)),out.after_sha256);await db.query('COMMIT');out.applied=true;}catch(e){await db.query('ROLLBACK');throw e;}}
fs.writeFileSync(__dirname+'/retry-fix-result.json',JSON.stringify(out,null,2));console.log(JSON.stringify(out));
}finally{await db.end();}}
main().catch(e=>{console.error(e.stack);process.exitCode=1;});
