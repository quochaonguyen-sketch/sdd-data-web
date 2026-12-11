"""Explicit OFF-by-default reader selection; live create adapter still needs qualification."""
from dataclasses import dataclass
from pathlib import Path
import time

from .delivery_export import (CreateWindow, CsvContract, ExportIncomplete, ExportSlice,
    collect_delivery_exports, parse_delivery_csv, task_condition_fingerprint)
from .delivery_export_checkpoint import ExportWindowCheckpoint
from .spx_export import ExportTaskJournal, require_task_scope, TASK_SUCCEEDED


def _digest(value):
    return isinstance(value, str) and len(value) == 64 and all(c in '0123456789abcdef' for c in value)


@dataclass(frozen=True)
class CreateTimeBoundaryContract:
    api_field: str
    inclusive_end: bool
    timezone: str
    evidence_sha256: str
    verified: bool = False
    inclusive_start: bool = True

    def validate(self):
        if not self.verified or not self.api_field or type(self.inclusive_end) is not bool or type(self.inclusive_start) is not bool or self.timezone != 'Asia/Ho_Chi_Minh' or not _digest(self.evidence_sha256):
            raise ExportIncomplete('SPX order-create boundary/inclusivity/timezone must be qualified first')

    def encode(self, window):
        self.validate()
        # Internal intervals always use [start, stop); translation is explicit,
        # never inferred from task ctime/mtime or an unqualified API sample.
        start = window.start if self.inclusive_start else window.start-1
        if start < 0:
            raise ExportIncomplete('Exclusive lower bound cannot represent this epoch-zero interval')
        return {self.api_field: f'{start},{window.stop-1 if self.inclusive_end else window.stop}'}


def csv_contract_digest(contract):
    return task_condition_fingerprint({'columns': contract.columns, 'statuses': contract.status_values,
        'datetime_format': contract.datetime_format, 'naive_timezone': str(contract.naive_timezone), 'delimiter': contract.delimiter})


@dataclass(frozen=True)
class ExportQualification:
    session_scope: str
    create_request_sha256: str
    full_condition_sha256: str
    csv_schema_sha256: str
    natural_reconciliation_sha256: str
    qualified: bool = False


@dataclass(frozen=True)
class DeliveryExportOptions:
    enabled: bool = False
    job_id: str | None = None
    window: CreateWindow | None = None
    adapter: object | None = None
    qualification: ExportQualification | None = None
    initial_parts: int = 10


@dataclass(frozen=True)
class ExportCsvBatch:
    content: bytes
    task: dict
    expected_unique: int | None
    truncated: bool = False


def select_inventory_reader(options=None, *, station_id):
    if options is None:
        return 'tracking'
    if not isinstance(options, DeliveryExportOptions):
        raise ValueError('Explicit DeliveryExportOptions required')
    if not options.enabled:
        return 'tracking'
    proof, adapter = options.qualification, options.adapter
    if not isinstance(proof, ExportQualification) or not proof.qualified or not proof.session_scope or not all(_digest(value) for value in
        [proof.create_request_sha256, proof.full_condition_sha256, proof.csv_schema_sha256, proof.natural_reconciliation_sha256]):
        raise ExportIncomplete('Export reader is OFF until create/full-condition/CSV/session/natural-count evidence is qualified')
    if not options.job_id or not isinstance(options.window, CreateWindow) or type(options.initial_parts) is not int or not 1 <= options.initial_parts <= 128:
        raise ExportIncomplete('Export requires a publication job, frozen create_time window and bounded sequential plan')
    if adapter is None or not isinstance(getattr(adapter, 'csv_contract', None), CsvContract) or not isinstance(getattr(adapter, 'boundary_contract', None), CreateTimeBoundaryContract):
        raise ExportIncomplete('No qualified live export adapter is configured; do not guess a create payload')
    adapter.boundary_contract.validate()
    adapter.csv_contract.validate()
    if proof.csv_schema_sha256 != csv_contract_digest(adapter.csv_contract):
        raise ExportIncomplete('CSV schema differs from the qualified schema')
    if getattr(adapter, 'session_scope', None) != proof.session_scope or getattr(adapter, 'backlog_filters', None) != {'order_status':'1', 'current_station_ids':str(station_id)}:
        raise ExportIncomplete('Export adapter differs from the qualified account/station/backlog status filters')
    if not all(callable(getattr(adapter, name, None)) for name in ['condition', 'fetch_csv', 'count_unique', 'reconcile_union']):
        raise ExportIncomplete('Qualified create/poll/download/independent-count adapter is incomplete')
    return 'export'


def validate_inventory_export_window(options, lookback_days):
    # Legacy InventoryClient uses start=int(now-lookback), end=int(now)-2 inclusive.
    # Preserve that width and freeze it for this publication's retries.
    if options.window.stop-options.window.start != lookback_days*86400-1 or options.window.stop > int(time.time())-1:
        raise ExportIncomplete('Frozen export window differs from the existing Delivery Backlog lookback/end cutoff')


def read_export_inventory(settings, *, root, options, stop_event=None):
    if select_inventory_reader(options, station_id=settings.station_id) != 'export':
        raise ExportIncomplete('Export reader was not explicitly selected')
    adapter, proof = options.adapter, options.qualification
    cancelled = stop_event.is_set if stop_event is not None else lambda: False
    if cancelled():
        raise ExportIncomplete('Export cancelled before reading source counts')
    expected = adapter.count_unique(options.window)
    if type(expected) is not int or expected < 0:
        raise ExportIncomplete('A qualified independent whole-window count is required')
    scope = task_condition_fingerprint({'session':proof.session_scope, 'station':str(settings.station_id),
        'window':[options.window.start,options.window.stop], 'initial_parts':options.initial_parts, 'expected_unique':expected,
        'request':proof.create_request_sha256, 'condition':proof.full_condition_sha256, 'csv':proof.csv_schema_sha256,
        'natural':proof.natural_reconciliation_sha256, 'boundary':adapter.boundary_contract.evidence_sha256,
        'boundary_field':adapter.boundary_contract.api_field, 'inclusive_start':adapter.boundary_contract.inclusive_start,
        'inclusive_end':adapter.boundary_contract.inclusive_end,
        'timezone':adapter.boundary_contract.timezone, 'filters':adapter.backlog_filters})
    folder = Path(root)/'data'/'delivery-export'
    checkpoint = ExportWindowCheckpoint(folder/'windows.sqlite', job_id=options.job_id, scope=scope)
    journal = None
    try:
        journal = ExportTaskJournal(folder/'tasks.sqlite')
        def fetch(window):
            if cancelled():
                raise ExportIncomplete('Export cancelled before creating/polling a task')
            condition = adapter.condition(window)
            if not isinstance(condition, dict) or not condition:
                raise ExportIncomplete('Exact full task condition is required for each create_time window')
            batch = adapter.fetch_csv(window, journal=journal, job_id=options.job_id)
            if not isinstance(batch, ExportCsvBatch):
                raise ExportIncomplete('Qualified adapter did not return a CSV task result')
            task = require_task_scope(batch.task, task_id=batch.task.get('task_id'), station_id=settings.station_id, condition=condition)
            if task['export_status'] != TASK_SUCCEEDED:
                raise ExportIncomplete('Do not accept CSV from a queued/running/failed export task')
            rows = parse_delivery_csv(batch.content, adapter.csv_contract, window, settings.station_id)
            return ExportSlice(rows, batch.expected_unique, task['task_id'], batch.truncated)
        rows, stats = collect_delivery_exports(options.window, fetch, expected_unique=expected,
            initial_parts=options.initial_parts, checkpoint=checkpoint, cancelled=cancelled)
        if cancelled():
            raise ExportIncomplete('Export cancelled before final completeness reconciliation')
        if adapter.count_unique(options.window) != expected or adapter.reconcile_union(options.window, rows) is not True:
            raise ExportIncomplete('Natural source changed or final export union does not reconcile; keep the old snapshot')
        return rows, {**stats, 'reader':'export', 'export_concurrency':1, 'publication_job':options.job_id}
    finally:
        if journal is not None:
            journal.close()
        checkpoint.close()
