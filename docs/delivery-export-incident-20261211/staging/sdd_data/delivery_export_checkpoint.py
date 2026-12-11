"""Private normalized-result checkpoints, publication scoped; never auth or signed URLs."""
import hashlib
import json
from pathlib import Path
import sqlite3

from .delivery_export import CSV_ALLOWED_FIELDS, ExportIncomplete, ExportSlice


class ExportWindowCheckpoint:
    def __init__(self, path, *, job_id, scope, max_bytes=128_000_000, allowed_fields=None):
        if not job_id or len(scope) != 64 or any(c not in '0123456789abcdef' for c in scope):
            raise ValueError('Publication identity and qualified plan SHA-256 are required')
        self.job_id, self.scope, self.max_bytes = job_id, scope, max_bytes
        self.allowed_fields = set(CSV_ALLOWED_FIELDS if allowed_fields is None else allowed_fields)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS plans(job TEXT PRIMARY KEY, scope TEXT NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS slices(job TEXT, start INTEGER, stop INTEGER, payload TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(job,start,stop))')
        try:
            with self.db:
                self.db.execute('INSERT OR IGNORE INTO plans VALUES(?,?)', (job_id, scope))
                if self.db.execute('SELECT scope FROM plans WHERE job=?', (job_id,)).fetchone()[0] != scope:
                    raise ExportIncomplete('Publication plan/filter/contract changed; do not mix old checkpoint data')
        except BaseException:
            self.db.close()
            raise

    def close(self):
        self.db.close()

    def get(self, window):
        record = self.db.execute('SELECT payload,digest FROM slices WHERE job=? AND start=? AND stop=?',
                                 (self.job_id, window.start, window.stop)).fetchone()
        if record is None:
            return None
        payload, digest = record
        if hashlib.sha256(payload.encode('utf-8')).hexdigest() != digest:
            raise ExportIncomplete('Export checkpoint checksum differs; do not resume a partial/corrupt result')
        try:
            value = json.loads(payload)
            return ExportSlice(**value)
        except (ValueError, TypeError):
            raise ExportIncomplete('Invalid export checkpoint payload') from None

    def put(self, window, result):
        allowed = self.allowed_fields
        if any(not isinstance(row, dict) or not set(row).issubset(allowed)
               or any(type(v) not in (str, int, type(None)) for v in row.values()) for row in result.rows):
            raise ExportIncomplete('Only normalized allowlisted CSV fields may enter the checkpoint')
        value = {'rows': result.rows, 'expected_unique': result.expected_unique,
                 'task_id': result.task_id, 'truncated': result.truncated}
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
        digest = hashlib.sha256(payload.encode('utf-8')).hexdigest()
        key = (self.job_id, window.start, window.stop)
        with self.db:
            existing = self.db.execute('SELECT digest FROM slices WHERE job=? AND start=? AND stop=?', key).fetchone()
            if existing:
                if existing[0] != digest:
                    raise ExportIncomplete('A completed export window already has a different result')
                return
            size = self.db.execute('SELECT coalesce(sum(length(cast(payload AS BLOB))),0) FROM slices WHERE job=?', (self.job_id,)).fetchone()[0]
            if size + len(payload.encode('utf-8')) > self.max_bytes:
                raise ExportIncomplete('Export checkpoint byte budget exhausted; keep the previous snapshot')
            self.db.execute('INSERT INTO slices VALUES(?,?,?,?,?)', (*key, payload, digest))
