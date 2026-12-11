import difflib
import hashlib
import json
from pathlib import Path
import zipfile

ROOT=Path('C:/code/sdd-web-data');folder=Path(__file__).parent
promotion=json.loads((folder/'promotion.json').read_text())
files=list(promotion['files'])+['tests/test_delivery_export_incident.py','tests/test_delivery_received_source.py']
digest=lambda path:hashlib.sha256(path.read_bytes()).hexdigest()
for name,expected in promotion['files'].items():
    if digest(ROOT/name)!=expected:raise RuntimeError('PROMOTED_SOURCE_CHANGED:'+name)
patches=[]
for name in promotion['files']:
    old=folder/'before'/name
    patches.extend(difflib.unified_diff(old.read_text(encoding='utf-8').splitlines(True) if old.exists() else [],(ROOT/name).read_text(encoding='utf-8').splitlines(True),fromfile='before/'+name,tofile='after/'+name))
(folder/'collector-review.diff').write_text(''.join(patches),encoding='utf-8')
(folder/'validation.json').write_text(json.dumps({'python':{'command':'python -m unittest tests.test_delivery_export_incident tests.test_delivery_received_source tests.test_delivery_export_files tests.test_delivery_export_ten_windows tests.test_delivery_export tests.test_delivery_inventory tests.test_source_worker tests.test_source_retry tests.test_source_control tests.test_pickup_export tests.test_pickup_inventory -q','candidate_tests':124,'promoted_tests':124,'exit_code':0},'node':{'command':'node --test tests/delivery-export-weight-roundtrip.test.mjs','tests':1,'exit_code':0},'reader_model_sha256':'085631d0785ce3e36df736d65a3a5428492c858cd4734027a3de5421b6ef951a','reader_matches_previously_deployed_isolated_stage':True,'actual_browser_paint_instrumented':False},indent=2),encoding='utf-8')
metadata=[p for p in folder.iterdir() if p.is_file() and p.suffix in ('.json','.md','.py','.cjs','.diff') and p.name!='package-checksums.json']
archive=folder/'delivery-export-incident-evidence.zip'
entries={**{f'source/{name}':ROOT/name for name in files},**{f'evidence/{p.name}':p for p in metadata}}
entries.update({f'before/{p.relative_to(folder/"before").as_posix()}':p for p in (folder/'before').rglob('*') if p.is_file()})
manifest={name:digest(path) for name,path in entries.items()}
with zipfile.ZipFile(archive,'w',zipfile.ZIP_DEFLATED) as z:
    for name,path in entries.items():z.write(path,name)
out={'archive':str(archive),'archive_sha256':digest(archive),'entries':manifest,'raw_business_data_included':False,'auth_or_signed_urls_included':False}
(folder/'package-checksums.json').write_text(json.dumps(out,indent=2),encoding='utf-8')
print(json.dumps({'archive':str(archive),'files':len(entries),'sha256':out['archive_sha256']}))
