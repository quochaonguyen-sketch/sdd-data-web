const fs=require('node:fs'),crypto=require('node:crypto');
const {pathToFileURL}=require('node:url');
const workspace='C:/Users/SPXVN19681/orca/workspaces/sdd-performance-project/fusilier',folder='C:/code/sdd-web-data/docs/delivery-export-incident-20261211';
const {authorizedCloudflare}=require(workspace+'/scripts/lib/cloudflare-shadow-auth.cjs');
async function main(){process.chdir(workspace);const expected=JSON.parse(fs.readFileSync('C:/Users/SPXVN19681/AppData/Local/SDD/delivery-export-incident-20261211/published-db-readback.json','utf8'));if(!expected.length)throw Error('DB_READBACK_REQUIRED');
 const job=expected[0].snapshot_id,api=authorizedCloudflare(),db='d1/database/17f6b726-d125-4045-9498-c2a33c9a7b8f/query';
 const query=async(sql,params=[])=>{const result=await api(db,{sql,params});return result[0].results;};
 const [head]=await query('SELECT snapshot_id,snapshot_at,order_count FROM delivery_backlog_live WHERE id=1');
 const out={checked_at:new Date().toISOString(),expected_snapshot:job,head,read_only:true,ready:head?.snapshot_id===job};
 if(!out.ready){fs.writeFileSync(folder+'/d1-reconciliation.json',JSON.stringify(out,null,2));console.log(JSON.stringify(out));return;}
 const chunks=await query('SELECT payload FROM delivery_backlog_live_chunks ORDER BY chunk_no');const rows=chunks.flatMap(c=>JSON.parse(c.payload)),map=new Map(rows.map(r=>[r.shipment_id,r]));let missing=0,mismatch=0;
 for(const row of expected){const got=map.get(row.shipment_id);if(!got){missing++;continue;}for(const key of ['input_weight_kg','received_time','ward','district','area','zone_id','status','order_type','cot_group']){if(key==='received_time'){if(Date.parse(got[key])!==Date.parse(row[key]))mismatch++;}else if(got[key]!==row[key])mismatch++;}const receivedDay=new Date(Date.parse(got.received_time)+7*3600000).toISOString().slice(0,10);if(receivedDay!==row.report_date)mismatch++;}
 const {normalizeRow,deliveryInventoryRows}=await import(pathToFileURL(workspace+'/components/lmhub-inventory/lmhub-inventory-model.ts').href);const ui=deliveryInventoryRows(rows.map(normalizeRow));
 out.rows=rows.length;out.unique=map.size;out.missing=missing;out.extra=rows.length-expected.length;out.field_mismatches=mismatch;out.report_date_checked_from_received_utc7=true;out.ui_model_rows=ui.length;out.ui_weight_matches_input=ui.every(row=>row.weight_kg===Number(row.input_weight_kg));out.kg_is_exact_string=rows.every(row=>typeof row.input_weight_kg==='string');out.all_passed=!missing&&!mismatch&&rows.length===expected.length&&map.size===rows.length&&ui.length===expected.length&&out.ui_weight_matches_input&&out.kg_is_exact_string;
 fs.writeFileSync(folder+'/d1-reconciliation.json',JSON.stringify(out,null,2));console.log(JSON.stringify(out));if(!out.all_passed)throw Error('D1_ROUNDTRIP_MISMATCH');
}
main().catch(error=>{console.error(JSON.stringify({error:/^[A-Z0-9_]+$/.test(error.message)?error.message:'Sanitized D1 check failed',code:error.code||error.name}));process.exitCode=1;});
