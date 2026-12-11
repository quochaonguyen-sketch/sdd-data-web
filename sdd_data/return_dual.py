"""Return-only durable intent. Source acceptance and dual completion are distinct."""
import json
import sqlite3
from pathlib import Path
from .delivery_dual import DualPending


class ReturnJournal:
    def __init__(self, root):
        folder = Path(root) / 'data'
        folder.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(folder / 'return-dual.sqlite', timeout=20)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS intents(job TEXT PRIMARY KEY,payload TEXT NOT NULL,state TEXT NOT NULL,receipt TEXT)')
        self.db.commit()

    def get(self, job):
        row = self.db.execute('SELECT payload FROM intents WHERE job=?', (job,)).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, job, rows, station):
        payload = json.dumps({'rows': rows, 'complete': True, 'station': station}, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO intents VALUES(?,?,'pending',NULL)", (job, payload))
        stored = self.get(job)
        if stored != json.loads(payload):
            raise ValueError('Return job already has a different durable intent')
        return stored

    def receipt(self, job, receipt):
        complete = receipt.get('source_committed') is True and receipt.get('cloudflare_committed') is True and receipt.get('state') == 'complete'
        with self.db:
            # A takeover may have no local payload; the server journal is then
            # the durable intent. Persist its receipt without inventing rows.
            self.db.execute("INSERT OR IGNORE INTO intents VALUES(?,?,'pending',NULL)", (job, json.dumps({'server_accepted': True})))
            self.db.execute('UPDATE intents SET state=?,receipt=? WHERE job=?', ('complete' if complete else 'pending', json.dumps(receipt), job))
            if complete:
                self.db.execute("UPDATE intents SET payload=? WHERE state='complete' AND rowid NOT IN (SELECT rowid FROM intents WHERE state='complete' ORDER BY rowid DESC LIMIT 24)", (json.dumps({'server_accepted': True, 'compacted': True}),))
        return complete

    def close(self):
        self.db.close()


def publish_return(boundary, journal, station, prepare):
    try:
        receipt = boundary.control.rpc('return_dual_status', p_job=boundary.job)
        if receipt:
            boundary.begin()
            if journal.receipt(boundary.job, receipt):
                return receipt
            raise DualPending('Cloudflare receipt pending')
        payload = journal.get(boundary.job)
        if payload and payload.get('server_accepted'):
            raise DualPending('Previously accepted server receipt unavailable')
        if payload is None:
            rows, stats = prepare()
            if stats.get('source_complete') is not True:
                raise ValueError('Incomplete return snapshot')
            payload = journal.save(boundary.job, rows, station)
        boundary.begin()
        boundary.control.rpc('publish_central_returns', p_job=boundary.job,
                             p_worker=boundary.worker, p_rows=payload['rows'], p_complete=payload['complete'], p_station=payload['station'])
        receipt = boundary.control.rpc('return_dual_status', p_job=boundary.job)
        if receipt and journal.receipt(boundary.job, receipt):
            return receipt
        raise DualPending('Cloudflare receipt pending')
    except DualPending:
        raise
    except Exception as error:
        from .retry import ControlError
        if isinstance(error, ControlError) and (error.status in (401, 403) or error.code in ('P0001', '22023', '23505', '22P02', '42501')):
            # Confirmed validation/authorization rejection is not an uncertain
            # commit. Preserve the failed intent for inspection; do not pin
            # future business windows behind an invalid old timestamp.
            with journal.db:
                journal.db.execute("UPDATE intents SET state='failed',receipt=? WHERE job=?", (json.dumps({'error_code': error.code}), boundary.job))
            raise
        if journal.get(boundary.job) is not None:
            raise DualPending('Durable return intent awaiting receipt') from error
        raise
