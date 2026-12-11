from pathlib import Path
import json,hashlib,difflib
stage=Path('C:/Users/SPXVN19681/AppData/Local/Temp/sdd-pickup-ui-20261211')
parent=Path('C:/Users/SPXVN19681/AppData/Local/Temp/sdd-delivery-weight-web-20261211')
folder=Path(__file__).resolve().parent
p=stage/'components/data-sources/data-sources-view.tsx';s=p.read_text(encoding='utf-8')
def change(old,new):
    global s
    assert s.count(old)==1,old
    s=s.replace(old,new)
change('const elapsed=jobDurationMs(job,state.serverTime),failures=sourceFailureRate(state.jobs,source.id);','const elapsed=jobDurationMs(job,state.serverTime),failures=sourceFailureRate(state.jobs,source.id),syncDisplay=job?pickupSyncDisplay(job):null;')
change('job?labels[job.status]:','job?(syncDisplay?.label??labels[job.status]):')
change('job?.phase==="publishing"&&','!syncDisplay&&job?.phase==="publishing"&&')
change('job?.message??','syncDisplay?.message??job?.message??')
change('<div className="ds-job-history">','{syncDisplay&&job?.sync&&<div className="space-y-1 text-xs text-blue-700" aria-live="polite">{syncDisplay.percent!==null&&<progress className="w-full accent-blue-600" aria-label="Tiến độ chuyển dữ liệu Cloudflare" max={100} value={syncDisplay.percent}/>}<p>Cập nhật {time(job.sync.checkedAt)} · Lượt {job.id.slice(0,8)}{job.sync.seq!==undefined&&` · #${job.sync.seq}`}</p></div>}\n          <div className="ds-job-history">')
change('catch(e){if(!(e instanceof Error&&e.name==="AbortError"))setError','catch(e){if(request===latestRequest.current&&!(e instanceof Error&&e.name==="AbortError"))setError')
p.write_text(s,encoding='utf-8')
files=['app/api/data-sources/route.ts','components/data-sources/data-sources-view.tsx']
overlays=[];diff=[]
sha=lambda s:hashlib.sha256(s.encode()).hexdigest()
for name in files:
    old=(parent/name).read_text(encoding='utf-8');new=(stage/name).read_text(encoding='utf-8')
    baseline='release/pickup-sync-baseline/'+name+'.baseline';b=stage/baseline;b.parent.mkdir(parents=True,exist_ok=True);b.write_text(old,encoding='utf-8')
    overlays.append({'path':name,'baseline_path':baseline,'baseline_sha256':sha(old),'patched_sha256':sha(new),'operations':[{'from':old,'to':new,'count':1}]})
    diff.extend(difflib.unified_diff(old.splitlines(True),new.splitlines(True),fromfile=name,tofile=name))
(stage/'release/pickup-sync-overlays.json').write_text(json.dumps(overlays,ensure_ascii=False,indent=2),encoding='utf-8')
(folder/'web-review.diff').write_text(''.join(diff),encoding='utf-8')
p=stage/'scripts/verify-production-provenance.cjs';s=p.read_text(encoding='utf-8')
assert "const notesPaths=" in s
s=s.replace(' const notesPaths='," const pickupSyncPaths=new Set(['app/api/data-sources/route.ts','components/data-sources/data-sources-view.tsx']);overlays.push(...JSON.parse(fs.readFileSync(path.join(root,'release/pickup-sync-overlays.json'),'utf8')));\n const notesPaths=",1)
s=s.replace('...deliveryWeightPaths,', '...pickupSyncPaths,...deliveryWeightPaths,',1)
s=s.replace("(deliveryWeightPaths.has(row.path)?", "(pickupSyncPaths.has(row.path)?'release/pickup-sync-baseline/':deliveryWeightPaths.has(row.path)?",1)
p.write_text(s,encoding='utf-8')
print(json.dumps({'protected_overlays':files,'new_helpers':['lib/data-sources/pickup-sync.ts','lib/data-sources/pickup-sync-server.ts']}))
