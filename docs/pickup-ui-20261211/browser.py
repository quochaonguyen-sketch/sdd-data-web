import json, subprocess, sys
from pathlib import Path
folder=Path(__file__).resolve().parent
expression='''(async()=>{const r=await fetch('/api/data-sources',{cache:'no-store'});const b=await r.json();return {url:location.href,hidden:document.hidden,status:r.status,headers:Object.fromEntries(r.headers.entries()),jobs:b.jobs?.filter(j=>j.source_id==='pickup_inventory'),source:b.sources?.find(s=>s.id==='pickup_inventory'),serverTime:b.serverTime};})()'''
if len(sys.argv)>2: expression=Path(sys.argv[2]).read_text(encoding='utf-8')
r=subprocess.run(['C:/Users/SPXVN19681/AppData/Local/Programs/orca/resources/bin/orca.exe','eval','--page','97e273b5-d55d-42ce-8749-105aa488615f','--expression',expression,'--json'],capture_output=True,text=True,encoding='utf-8')
(folder/sys.argv[1]).write_text(r.stdout,encoding='utf-8'); print(r.stdout)
