from pathlib import Path
import hashlib,json,shutil
base=Path('C:/Users/SPXVN19681/AppData/Local/Temp/sdd-delivery-weight-web-20261211')
web=Path('C:/Users/SPXVN19681/orca/workspaces/sdd-performance-project/fusilier')
folder=Path(__file__).resolve().parent
stage=Path('C:/Users/SPXVN19681/AppData/Local/Temp/sdd-pickup-ui-20261211')
stage.mkdir(exist_ok=True)
previous=Path('C:/code/sdd-web-data/docs/delivery-export-20261211')
files={r['path']:r['sha256'] for r in json.loads((previous/'web-staging-inputs.json').read_text())['inputs']}
files.update({r['path']:r['sha256'] for r in json.loads((previous/'web-additional-runtime-inputs.json').read_text())['files']})
allowed={'components/lmhub-inventory/lmhub-inventory-model.ts','app/api/inventory-delivery/route.ts','scripts/verify-production-provenance.cjs','release/delivery-received-overlays.json'}
rows=[]
for name,expected in files.items():
    p=base/name
    assert p.is_file(),name
    content=p.read_bytes();got=hashlib.sha256(content).hexdigest()
    if got!=expected:
        assert name in allowed,('Previous source drift',name,got,expected)
        assert content.replace(b'\r\n',b'\n')==(web/name).read_bytes().replace(b'\r\n',b'\n'),name
    target=stage/name;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(content)
    rows.append({'path':name,'sha256':got})
# The exact current provenance/overlay metadata is reviewed and verified separately.
for name in ['release','scripts']:
    if name=='release':shutil.copytree(web/name,stage/name,dirs_exist_ok=True)
for name in ['AGENTS.md','CLAUDE.md']:
    if (base/name).exists():shutil.copyfile(base/name,stage/name)
(folder/'staging-inputs.json').write_text(json.dumps({'stage':str(stage),'parent_version':'52daa5ad-6f16-432d-a520-81a0c89517a7','files':rows,'secrets_copied':False},indent=2))
print(json.dumps({'stage':str(stage),'files':len(rows)}))
