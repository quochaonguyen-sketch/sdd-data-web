const {test}=require('node:test'),assert=require('node:assert/strict');
const {pickupSyncDisplay}=require('C:/Users/SPXVN19681/AppData/Local/Temp/sdd-pickup-ui-20261211/lib/data-sources/pickup-sync.ts');
const job={source_id:'pickup_inventory',status:'QUEUED'};
test('staging shows measured percent and never success',()=>{const v=pickupSyncDisplay({...job,sync:{state:'staging',parts:2050,stagedParts:1280,rows:14018}});assert.equal(v.label,'Đang đồng bộ Cloudflare');assert.equal(v.percent,62);assert(v.message.includes('1.280/2.050'));});
test('all staged without verified receipt still checks Cloudflare',()=>{const v=pickupSyncDisplay({...job,sync:{state:'verifying',parts:2050,stagedParts:2050}});assert.equal(v.percent,100);assert.equal(v.label,'Đang kiểm tra Cloudflare');});
test('source ACK and job completion remain distinct',()=>{assert.equal(pickupSyncDisplay({...job,sync:{state:'awaiting_ack'}}).label,'Đang xác nhận đồng bộ');assert.equal(pickupSyncDisplay({...job,sync:{state:'awaiting_finish'}}).label,'Đã đồng bộ · chờ hoàn tất');});
test('unavailable progress never claims success',()=>{assert.equal(pickupSyncDisplay({...job,sync:{state:'unavailable'}}).label,'Đang kiểm tra đồng bộ');});
test('completed jobs and other sources retain real status',()=>{assert.equal(pickupSyncDisplay({...job,status:'SUCCEEDED',sync:{state:'staging'}}),null);assert.equal(pickupSyncDisplay({...job,source_id:'delivery_inventory',sync:{state:'staging'}}),null);});
