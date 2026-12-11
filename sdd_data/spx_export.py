"""SPX export lifecycle support, deliberately not activated in source_job.

GET contracts and new task status codes were read from the current SPX frontend.
No create payload is guessed: production creation/CSV/boundary qualification is
still required before connecting this candidate to Delivery Backlog.
"""
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlparse

import requests

from .clients import SpxClient
from .delivery_export import ExportIncomplete, task_condition_fingerprint

TASK_LIST = 'https://spx.shopee.vn/spxdata/api/export_platform/export_task/list_for_portal'
SIGNED_DOWNLOAD = 'https://spx.shopee.vn/spxdata/api/export_platform/export_task/get_signed_download_url'
# Frontend asset evidence only; this module never invokes a create endpoint.
FMS_FORWARD_CREATE_CANDIDATE = '/api/fleet_order/order/export/forward'
TASK_PENDING, TASK_RUNNING, TASK_SUCCEEDED, TASK_FAILED, TASK_KILLED = 0, 1, 2, 3, 11


def require_task_scope(task, *, task_id, station_id, condition, biz_name='fleet_order', export_name='export_forward_order'):
    if not isinstance(task, dict) or str(task.get('task_id')) != str(task_id) or str(task.get('station_id')) != str(station_id) or task.get('biz_name') != biz_name or task.get('export_name') != export_name:
        raise ExportIncomplete('Export task does not match the expected identity, hub or report')
    actual = task.get('condition')
    try:
        actual = json.loads(actual) if isinstance(actual, str) else actual
        if not isinstance(actual, dict) or task_condition_fingerprint(actual) != task_condition_fingerprint(condition):
            raise ValueError('different condition')
    except (ValueError, TypeError):
        raise ExportIncomplete('Export task condition is incomplete or differs from the exact requested filters') from None
    # Task ctime/mtime are never used as order create_time.
    if type(task.get('export_status')) is not int or task.get('export_status') not in {TASK_PENDING, TASK_RUNNING, TASK_SUCCEEDED, TASK_FAILED, TASK_KILLED}:
        raise ExportIncomplete('Unknown SPX export state; keep the old snapshot')
    return task


def export_scope(station_id, condition, *, biz_name='fleet_order', export_name='export_forward_order'):
    return task_condition_fingerprint({'station_id': str(station_id), 'condition': condition, 'biz_name': biz_name, 'export_name': export_name})


class ExportTaskJournal:
    """Persist only job + filter digest + exact task ID; no URL, auth or CSV PII.

    The before-create intent prevents duplicate exports after an uncertain HTTP
    response. Such an intent needs explicit matching-task recovery, not retry.
    Job identities must be publication-specific; completed live data is never
    reused across independent collection jobs.
    """
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS export_tasks(job TEXT, scope TEXT, task_id INTEGER, state TEXT NOT NULL, intent_at INTEGER NOT NULL, PRIMARY KEY(job,scope))')
        self.db.commit()

    def close(self):
        self.db.close()

    def task(self, job, scope):
        row = self.db.execute('SELECT task_id,state,intent_at FROM export_tasks WHERE job=? AND scope=?', (job, scope)).fetchone()
        return {'task_id': row[0], 'state': row[1], 'intent_at': row[2]} if row else None

    def acquire(self, job, scope, create_qualified_task):
        if not job or not scope:
            raise ValueError('Publication job and filter scope required')
        existing = self.task(job, scope)
        if existing:
            if existing['task_id']:
                return existing['task_id']
            raise ExportIncomplete('An export create response is uncertain; reconcile its exact task before retrying')
        try:
            with self.db:
                self.db.execute('INSERT INTO export_tasks VALUES(?,?,NULL,?,?)', (job, scope, 'creating', int(time.time())))
        except sqlite3.IntegrityError:
            raise ExportIncomplete('Another attempt owns this exact export intent') from None
        # Intentionally no automatic retry around creation.
        try:
            task_id = create_qualified_task()
        except Exception:
            raise ExportIncomplete('Export create response is uncertain; keep intent and reconcile before another create') from None
        if type(task_id) is not int or task_id <= 0:
            raise ExportIncomplete('Export create did not return a valid exact task identity')
        with self.db:
            self.db.execute('UPDATE export_tasks SET task_id=?,state=? WHERE job=? AND scope=?', (task_id, 'submitted', job, scope))
        return task_id

    def recover(self, job, scope, matching_tasks):
        existing = self.task(job, scope)
        if not existing or existing['task_id'] or len(matching_tasks) != 1:
            raise ExportIncomplete('Uncertain export intent needs exactly one fully matched task')
        task_id = matching_tasks[0]['task_id']
        candidate = matching_tasks[0]
        try:
            condition = candidate['condition']
            condition = json.loads(condition) if isinstance(condition, str) else condition
            actual_scope = export_scope(candidate['station_id'], condition, biz_name=candidate['biz_name'], export_name=candidate['export_name'])
        except (ValueError, TypeError, KeyError):
            raise ExportIncomplete('Recovered task has an incomplete condition or identity') from None
        if actual_scope != scope:
            raise ExportIncomplete('Recovered task differs from the persisted export scope')
        if type(candidate.get('ctime')) is not int or candidate['ctime'] < existing['intent_at']:
            raise ExportIncomplete('Recovered task predates the publication intent; do not reuse an old live snapshot')
        if type(task_id) is not int or task_id <= 0:
            raise ExportIncomplete('Invalid recovered task identity')
        with self.db:
            self.db.execute('UPDATE export_tasks SET task_id=?,state=? WHERE job=? AND scope=?', (task_id, 'recovered', job, scope))


def bounded_task_scan(fetch_page, *, max_pages=10, max_tasks=200):
    """Adapter supplies a verified server cursor; never invent a pagination key.

    fetch_page(cursor, count) -> (tasks, next_cursor). Repeated cursors or task
    IDs, an incomplete page contract, and exhaustion fail closed.
    """
    cursor, cursors, tasks, seen_ids = None, set(), [], set()
    for _ in range(max_pages):
        batch, next_cursor = fetch_page(cursor, min(20, max_tasks - len(tasks)))
        if not isinstance(batch, list) or len(batch) > 20:
            raise ExportIncomplete('Invalid bounded export list page')
        for task in batch:
            identity = task.get('task_id') if isinstance(task, dict) else None
            if type(identity) is not int or identity in seen_ids:
                raise ExportIncomplete('Export list repeats or omits task identities')
            seen_ids.add(identity)
        tasks.extend(batch)
        if len(tasks) > max_tasks:
            raise ExportIncomplete('Export list budget exhausted')
        if next_cursor is None:
            return tasks
        fingerprint = task_condition_fingerprint({'cursor': next_cursor})
        if fingerprint in cursors or len(tasks) >= max_tasks:
            raise ExportIncomplete('Export list cursor repeats or exceeds the bounded scan')
        cursors.add(fingerprint)
        cursor = next_cursor
    raise ExportIncomplete('Export list page budget exhausted')


class SpxExportClient(SpxClient):
    def _get_export_data(self, endpoint, params):
        try:
            response = self.session().get(endpoint, params=params, timeout=(10, 30), allow_redirects=False)
            if response.status_code != 200:
                raise ExportIncomplete(f'SPX export HTTP {response.status_code}; no empty success')
            body = response.json()
        except (requests.RequestException, ValueError):
            raise ExportIncomplete('SPX export transport or JSON failed; no credentials/URL logged') from None
        finally:
            if 'response' in locals():
                response.close()
        if not isinstance(body, dict) or body.get('retcode') not in (0, '0') or not isinstance(body.get('data'), dict):
            raise ExportIncomplete('SPX rejected export metadata; keep the previous snapshot')
        return body['data']

    def task(self, task_id):
        if type(task_id) is not int or task_id <= 0:
            raise ValueError('Exact task ID required')
        # task_ids polling is present in the actual frontend. It avoids scanning
        # arbitrary latest tasks or relying on task metadata as order filters.
        data = self._get_export_data(TASK_LIST, {'count': 1, 'task_ids': str(task_id)})
        rows = data.get('task_list')
        if not isinstance(rows, list) or len(rows) != 1 or str(rows[0].get('task_id')) != str(task_id):
            raise ExportIncomplete('Exact export task is missing or unavailable to this session')
        return rows[0]

    def wait_for_task(self, task_id, *, station_id, condition, timeout=180, cancelled=lambda: False, sleep=time.sleep, monotonic=time.monotonic, biz_name='fleet_order', export_name='export_forward_order', metrics=None):
        deadline, attempt = monotonic() + timeout, 0
        while monotonic() < deadline:
            if cancelled():
                raise ExportIncomplete('Export polling cancelled')
            began = monotonic()
            task = require_task_scope(self.task(task_id), task_id=task_id, station_id=station_id, condition=condition, biz_name=biz_name, export_name=export_name)
            if metrics is not None:
                metrics.record('poll_http', monotonic() - began, task_id=task_id, state=task['export_status'])
            state = task['export_status']
            if state == TASK_SUCCEEDED:
                if metrics is not None and type(task.get('ctime')) is int and type(task.get('mtime')) is int and task['mtime'] >= task['ctime']:
                    metrics.record('server_queue_and_export', task['mtime'] - task['ctime'], task_id=task_id)
                return task
            if state in (TASK_FAILED, TASK_KILLED):
                raise ExportIncomplete('Exact SPX export task failed or was killed; no automatic export spam')
            began = monotonic()
            sleep(min(2 ** min(attempt, 4), max(0, deadline - monotonic())))
            if metrics is not None:
                metrics.record('poll_sleep', monotonic() - began, task_id=task_id)
            attempt += 1
        raise ExportIncomplete('Export task still queued/running at bounded timeout; resume the same task later')

    def download_csv(self, task_id, *, allowed_hosts, cancelled=lambda: False, anonymous_session=None):
        return self.download_export(task_id, allowed_hosts=allowed_hosts, cancelled=cancelled, anonymous_session=anonymous_session,
                                    allowed_content_types={'text/csv', 'application/csv', 'application/octet-stream', 'text/plain', 'application/vnd.ms-excel'})

    def download_export(self, task_id, *, allowed_hosts, cancelled=lambda: False, anonymous_session=None, allowed_content_types=None, max_bytes=64_000_000):
        if not allowed_hosts:
            raise ExportIncomplete('Download host must be qualified from an authorized real export')
        if allowed_content_types is None:
            allowed_content_types = {'text/csv', 'application/csv', 'application/octet-stream', 'text/plain', 'application/vnd.ms-excel',
                                     'application/zip', 'application/x-zip-compressed', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'}
        session = anonymous_session or requests.Session()
        try:
            for attempt in range(2):
                if cancelled():
                    raise ExportIncomplete('Export download cancelled')
                data = self._get_export_data(SIGNED_DOWNLOAD, {'source': 'fms', 'task_id': task_id})
                url, expiry = data.get('download_url'), data.get('expire_in_sec')
                parsed = urlparse(url) if isinstance(url, str) else None
                if not parsed or parsed.scheme != 'https' or parsed.hostname not in allowed_hosts or parsed.username or parsed.password or not isinstance(expiry, (int, float)) or expiry <= 0:
                    raise ExportIncomplete('Signed download URL is absent, expired or outside the qualified host')
                try:
                    with session.get(url, stream=True, timeout=(10, 60), allow_redirects=False) as response:
                        if response.status_code in (401, 403) and attempt == 0:
                            continue  # Request a new signed URL for the SAME exact task.
                        if response.status_code != 200:
                            raise ExportIncomplete(f'Export download HTTP {response.status_code}; keep the old snapshot')
                        kind = response.headers.get('Content-Type', '').split(';')[0].strip().lower()
                        if kind not in allowed_content_types:
                            raise ExportIncomplete('Download is not an allowed export content type')
                        content = bytearray()
                        for chunk in response.iter_content(65536):
                            if cancelled():
                                raise ExportIncomplete('Export download cancelled')
                            content.extend(chunk)
                            if len(content) > max_bytes:
                                raise ExportIncomplete('Export download exceeds bounded size')
                        if not content:
                            raise ExportIncomplete('Export download is empty')
                        return bytes(content)
                except requests.RequestException:
                    raise ExportIncomplete('Export storage transport failed; signed URL was not logged') from None
            raise ExportIncomplete('Signed URL refresh did not yield a downloadable export')
        finally:
            if anonymous_session is None:
                session.close()
