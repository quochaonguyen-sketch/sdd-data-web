"""Run an already-owned WH job once, maintaining its worker heartbeat."""
import json
from pathlib import Path
import subprocess
import sys
import threading

from .config import ROOT,Settings
from .source_control import Control


def main():
    receipt=Path(sys.argv[1])
    job=json.loads(receipt.read_text(encoding='utf-8-sig'))
    assert job['source_id']=='wh_tracking'
    settings=Settings.load()
    control=Control(settings)
    control.rpc('pulse_data_source_worker',p_worker=job['worker_id'],p_hostname=job['hostname'],
                p_version='wh1-csv1-once',p_concurrency=1)
    stopped=threading.Event()
    def pulse():
        while not stopped.wait(5):
            try:
                control.rpc('pulse_data_source_worker',p_worker=job['worker_id'],
                            p_hostname=job['hostname'],p_version='wh1-csv1-once',p_concurrency=1)
            except Exception:
                pass
    thread=threading.Thread(target=pulse,daemon=True);thread.start()
    cancel=ROOT/'data'/'source-worker'/f"{job['id']}.cancel"
    cancel.parent.mkdir(parents=True,exist_ok=True)
    try:
        with (receipt.parent/'source-run.log').open('ab') as output:
            process=subprocess.run([sys.executable,'-X','utf8','-m','sdd_data.source_job',
                '--job',job['id'],'--worker',job['worker_id'],'--source','wh_tracking',
                '--day',job['report_date'],'--attempt',str(job.get('retry_count',0)),
                '--cancel-file',str(cancel)],cwd=ROOT,stdout=output,stderr=output)
        print(json.dumps({'job':job['id'],'exit_code':process.returncode}),flush=True)
        return process.returncode
    finally:
        stopped.set();thread.join(timeout=15);control.close()


if __name__=='__main__':sys.exit(main())
