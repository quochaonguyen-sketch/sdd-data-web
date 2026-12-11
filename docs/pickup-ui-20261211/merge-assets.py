from pathlib import Path
from zipfile import ZipFile
import hashlib,json
archive=Path('C:/code/sdd-web-data/docs/delivery-export-20261211/delivery-received-worker-52daa5ad.zip')
assert hashlib.sha256(archive.read_bytes()).hexdigest()=='d59e89a2217e94d9566a94f2bf429dea0b199ba72ac30fbcd576b3df95898017'
root=Path('C:/Users/SPXVN19681/AppData/Local/Temp/sdd-pickup-ui-20261211')
assets=[]
with ZipFile(archive) as z:
    for name in z.namelist():
        if not name.startswith('.open-next/assets/') or name.endswith('/'):continue
        target=root/name;content=z.read(name)
        if target.exists():assert target.read_bytes()==content,('Parent asset URL collision',name)
        else:target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(content)
        assets.append({'path':name,'sha256':hashlib.sha256(content).hexdigest()})
Path(__file__).with_name('parent-assets.json').write_text(json.dumps(assets,indent=2))
print(json.dumps({'parent_assets_preserved':len(assets),'collisions':0}))
