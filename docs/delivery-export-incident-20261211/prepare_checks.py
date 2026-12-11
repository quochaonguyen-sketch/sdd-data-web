from pathlib import Path
import os
source=Path(os.environ['TEMP'])/'sdd-delivery-live-20261211'
target=Path(__file__).parent
for name in ['verify_production.py','verify_d1.cjs']:
    body=(source/name).read_text(encoding='utf-8')
    body=body.replace('docs/delivery-export-20261211','docs/delivery-export-incident-20261211').replace('production-run-intent.json','run-intent.json').replace('delivery-export-live-20261211','delivery-export-incident-20261211')
    (target/name).write_text(body,encoding='utf-8')
(Path(os.environ['LOCALAPPDATA'])/'SDD/delivery-export-incident-20261211').mkdir(exist_ok=True)
