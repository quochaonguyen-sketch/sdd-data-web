"""Explicit OFF-by-default pickup export reader selection; live adapter still needs qualification."""
from dataclasses import dataclass
from pathlib import Path
import time

from .delivery_export import CreateWindow, ExportIncomplete, ExportSlice, task_condition_fingerprint
from .delivery_export_checkpoint import ExportWindowCheckpoint
from .delivery_export_source import CreateTimeBoundaryContract, csv_contract_digest
from .pickup_export import CSV_ALLOWED_FIELDS, PickupCsvContract, collect_pickup_exports, parse_pickup_csv, parse_pickup_export_content
from .spx_export import ExportTaskJournal, require_task_scope, TASK_SUCCEEDED


def _digest(value):
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


@dataclass(frozen=True)
class PickupExportQualification:
    session_scope: str
    create_request_sha256: str
    full_condition_sha256: str
    csv_schema_sha256: str
    natural_reconciliation_sha256: str
    qualified: bool = False


@dataclass(frozen=True)
class PickupExportOptions:
    enabled: bool = False
    job_id: str | None = None
    window: CreateWindow | None = None
    adapter: object | None = None
    qualification: PickupExportQualification | None = None
    initial_parts: int = 10


@dataclass(frozen=True)
class ExportCsvBatch:
    content: bytes
    task: dict
    expected_unique: int | None
    truncated: bool = False


def select_pickup_inventory_reader(options=None, *, station_id):
    if options is None:
        return 'tracking'
    if not isinstance(options, PickupExportOptions):
        raise ValueError('Explicit PickupExportOptions required')
    if not options.enabled:
        return 'tracking'
    proof, adapter = options.qualification, options.adapter
    if not isinstance(proof, PickupExportQualification) or not proof.qualified or not proof.session_scope or not all(_digest(value) for value in
        [proof.create_request_sha256, proof.full_condition_sha256, proof.csv_schema_sha256, proof.natural_reconciliation_sha256]):
        raise ExportIncomplete('Pickup export reader is OFF until create/full-condition/CSV/session/natural-count evidence is qualified')
    if not options.job_id or not isinstance(options.window, CreateWindow) or type(options.initial_parts) is not int or not 1 <= options.initial_parts <= 128:
        raise ExportIncomplete('Pickup export requires a publication job, frozen create_time window and bounded sequential plan')
    if adapter is None or not isinstance(getattr(adapter, 'csv_contract', None), PickupCsvContract) or not isinstance(getattr(adapter, 'boundary_contract', None), CreateTimeBoundaryContract):
        raise ExportIncomplete('No qualified live pickup export adapter is configured; do not guess a create payload')
    adapter.boundary_contract.validate()
    adapter.csv_contract.validate()
    if proof.csv_schema_sha256 != csv_contract_digest(adapter.csv_contract):
        raise ExportIncomplete('Pickup CSV schema differs from the qualified schema')
    if getattr(adapter, 'session_scope', None) != proof.session_scope or getattr(adapter, 'pickup_filters', None) != {'pickup_station_ids': str(station_id)}:
        raise ExportIncomplete('Pickup export adapter differs from the qualified account/station filters')
    if not all(callable(getattr(adapter, name, None)) for name in ['condition', 'fetch_csv', 'count_unique', 'reconcile_union']):
        raise ExportIncomplete('Qualified pickup create/poll/download/independent-count adapter is incomplete')
    return 'export'


def validate_pickup_export_window(options, snapshot=None):
    # Pickup live window: Created from yesterday 15:00 to today 15:00 (exclusive)
    # and Assigned over the full live read range. The export candidate must be
    # called with an explicitly frozen window; callers own that freeze.
    if options.window.stop > int(time.time()):
        raise ExportIncomplete('Frozen pickup export window cannot end in the future')


PICKUP_EXPORT_CREATE = 'https://spx.shopee.vn/api/admin/pickup/fm_hub/pickup_order/export'


class PickupExportSpxAdapter:
    """Qualified-only real adapter template from owner evidence (task 26128463).

    Evidence: GET /api/admin/pickup/fm_hub/pickup_order/export with
    ctime=start,end (epoch seconds, Asia/Ho_Chi_Minh boundaries), status=2,0,
    pickup_attempts=0,0 and format_condition string. Task condition returned by
    export platform uses gte/lte on ctime and pickup_attempts and in.status.
    No signed URL/auth is stored.
    """
    biz_name = 'pickup'
    export_name = 'pickup_order'

    def __init__(self, client, *, station_id, csv_contract, boundary_contract, session_scope,
                 pickup_filters=None, download_hosts=None):
        self.client = client
        self.station_id = str(station_id)
        self.csv_contract = csv_contract
        self.boundary_contract = boundary_contract
        self.session_scope = session_scope
        self.pickup_filters = pickup_filters or {'pickup_station_ids': str(station_id)}
        self.download_hosts = set(download_hosts or [])

    def _format_condition(self, window):
        # Owner-provided format string shape; timestamps rendered as Asia/Ho_Chi_Minh.
        from datetime import datetime
        tz = self.boundary_contract.timezone
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(tz) if isinstance(tz, str) else tz
        start = datetime.fromtimestamp(window.start, zone)
        # API evidence used inclusive end 23:59:59; internal window is half-open.
        end = datetime.fromtimestamp(window.stop - 1, zone)
        return ("Status= Assigned,Created; Pickup Attempts Start= 0; Pickup Attempts End= 0; "
                f"Created Time= {start:%Y-%m-%d %H:%M:%S},{end:%Y-%m-%d %H:%M:%S}")

    def condition(self, window):
        self.boundary_contract.validate()
        # Match real task condition shape observed for task 26128463.
        end = window.stop - 1 if self.boundary_contract.inclusive_end else window.stop
        start = window.start if self.boundary_contract.inclusive_start else window.start - 1
        return {
            'eq': {'1': 1, 'station_id': int(self.station_id)},
            'gte': {'ctime': start, 'pickup_attempts': 0},
            'in': {'status': '2,0'},
            'lte': {'ctime': end, 'pickup_attempts': 0},
        }

    def count_unique(self, window):
        # No independent unique-count endpoint proven from evidence; caller must not mark qualified without it.
        raise ExportIncomplete('Pickup independent unique-count source is not qualified')

    def reconcile_union(self, window, rows):
        return False

    def create_export_task(self, window):
        end = window.stop - 1 if self.boundary_contract.inclusive_end else window.stop
        start = window.start if self.boundary_contract.inclusive_start else window.start - 1
        params = {
            'ctime': f'{start},{end}',
            'status': '2,0',
            'format_condition': self._format_condition(window),
            'pickup_attempts': '0,0',
        }
        response = self.client.session().get(PICKUP_EXPORT_CREATE, params=params, timeout=(10, 30), allow_redirects=False)
        if response.status_code != 200:
            raise ExportIncomplete('Pickup export create HTTP failure')
        body = response.json()
        if not isinstance(body, dict) or body.get('retcode') not in (0, '0'):
            raise ExportIncomplete('Pickup export create rejected')
        data = body.get('data')
        task_id = data.get('task_id') if isinstance(data, dict) else None
        if not isinstance(task_id, int):
            raise ExportIncomplete('Pickup export create did not return task_id')
        return task_id

    def fetch_csv(self, window, *, journal, job_id):
        condition = self.condition(window)
        scope = export_scope(self.station_id, condition, biz_name=self.biz_name, export_name=self.export_name)
        def create():
            return self.create_export_task(window)
        task_id = journal.acquire(job_id, scope, create)
        task = self.client.wait_for_task(task_id, station_id=self.station_id, condition=condition, biz_name=self.biz_name, export_name=self.export_name)
        return ExportCsvBatch(content=b'', task=task, expected_unique=None, truncated=False)

    def download_task_export(self, task_id, *, cancelled=lambda: False):
        return self.client.download_export(task_id, allowed_hosts=self.download_hosts, cancelled=cancelled,
                                           allowed_content_types={'application/zip', 'application/x-zip-compressed', 'application/octet-stream',
                                                                  'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'})


def read_pickup_export_inventory(settings, *, root, options, stop_event=None, on_leaf_rows=None):
    if select_pickup_inventory_reader(options, station_id=settings.station_id) != 'export':
        raise ExportIncomplete('Pickup export reader was not explicitly selected')
    adapter, proof = options.adapter, options.qualification
    cancelled = stop_event.is_set if stop_event is not None else lambda: False
    if cancelled():
        raise ExportIncomplete('Pickup export cancelled before reading source counts')
    expected = adapter.count_unique(options.window)
    if type(expected) is not int or expected < 0:
        raise ExportIncomplete('A qualified independent whole-window count is required')
    scope = task_condition_fingerprint({'session': proof.session_scope, 'station': str(settings.station_id),
        'window': [options.window.start, options.window.stop], 'initial_parts': options.initial_parts, 'expected_unique': expected,
        'request': proof.create_request_sha256, 'condition': proof.full_condition_sha256, 'csv': proof.csv_schema_sha256,
        'natural': proof.natural_reconciliation_sha256, 'boundary': adapter.boundary_contract.evidence_sha256,
        'boundary_field': adapter.boundary_contract.api_field, 'inclusive_start': adapter.boundary_contract.inclusive_start,
        'inclusive_end': adapter.boundary_contract.inclusive_end,
        'timezone': adapter.boundary_contract.timezone, 'filters': adapter.pickup_filters})
    folder = Path(root) / 'data' / 'pickup-export'
    checkpoint = ExportWindowCheckpoint(folder / 'windows.sqlite', job_id=options.job_id, scope=scope, allowed_fields=CSV_ALLOWED_FIELDS)
    journal = None
    try:
        journal = ExportTaskJournal(folder / 'tasks.sqlite')
        def fetch(window):
            if cancelled():
                raise ExportIncomplete('Pickup export cancelled before creating/polling a task')
            condition = adapter.condition(window)
            if not isinstance(condition, dict) or not condition:
                raise ExportIncomplete('Exact full task condition is required for each create_time window')
            batch = adapter.fetch_csv(window, journal=journal, job_id=options.job_id)
            if not isinstance(batch, ExportCsvBatch):
                raise ExportIncomplete('Qualified adapter did not return a CSV task result')
            task = require_task_scope(batch.task, task_id=batch.task.get('task_id'), station_id=settings.station_id, condition=condition,
                                      biz_name=getattr(adapter, 'biz_name', 'fleet_order'),
                                      export_name=getattr(adapter, 'export_name', 'export_forward_order'))
            if task['export_status'] != TASK_SUCCEEDED:
                raise ExportIncomplete('Do not accept CSV from a queued/running/failed export task')
            content = batch.content
            # Real pickup export is a ZIP of XLSX parts (evidence task 26128463). Parse all parts.
            if hasattr(adapter, 'download_task_export'):
                content = adapter.download_task_export(task['task_id'], cancelled=cancelled)
            rows = parse_pickup_export_content(content, adapter.csv_contract, window, settings.station_id)
            return ExportSlice(rows, batch.expected_unique, task['task_id'], batch.truncated)
        rows, stats = collect_pickup_exports(options.window, fetch, expected_unique=expected,
            initial_parts=options.initial_parts, checkpoint=checkpoint, cancelled=cancelled, on_leaf_rows=on_leaf_rows)
        if cancelled():
            raise ExportIncomplete('Pickup export cancelled before final completeness reconciliation')
        if adapter.count_unique(options.window) != expected or adapter.reconcile_union(options.window, rows) is not True:
            raise ExportIncomplete('Natural source changed or final export union does not reconcile; keep the old snapshot')
        return rows, {**stats, 'reader': 'export', 'export_concurrency': 1, 'publication_job': options.job_id}
    finally:
        if journal is not None:
            journal.close()
        checkpoint.close()
