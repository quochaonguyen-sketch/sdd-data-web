"""Qualification-only SPX Delivery CSV planner. Not wired into a publisher or daemon.

Order create_time is independent of export task ctime/mtime. Intervals here are
half-open epoch seconds; the API adapter must prove its boundary translation.
"""
from dataclasses import dataclass
from datetime import datetime
import csv
import hashlib
import io
import json

CSV_REQUIRED_FIELDS = {'shipment_id', 'create_time', 'current_station_received_time', 'order_status', 'current_station_id', 'pickup_station_name', 'driver_id', 'driver_name'}
CSV_ALLOWED_FIELDS = CSV_REQUIRED_FIELDS | {'rider_id', 'rider_name', 'zone_id', 'receiver_zone_id', 'buyer_zone_id', 'receiver_ward_name', 'buyer_ward_name', 'receiver_district_name', 'buyer_district_name', 'lowest_buyer_address_id', 'lowest_buyer_address_name'}

class ExportIncomplete(RuntimeError):
    """Keep the existing snapshot when completeness cannot be established."""


@dataclass(frozen=True)
class CreateWindow:
    start: int
    stop: int

    def __post_init__(self):
        if type(self.start) is not int or type(self.stop) is not int or self.start < 0 or self.stop <= self.start:
            raise ValueError('Invalid half-open order create_time interval')

    def split(self):
        if self.stop - self.start <= 1:
            raise ExportIncomplete('One create_time second still reaches the CSV cap; completeness is unproven')
        middle = (self.start + self.stop) // 2
        return CreateWindow(self.start, middle), CreateWindow(middle, self.stop)


def initial_create_windows(window: CreateWindow, parts=10):
    """Ten sequential TIME intervals, never ten concurrent or equal-order batches."""
    if type(parts) is not int or not 1 <= parts <= 128:
        raise ValueError('Initial window count must be an integer from 1 to 128')
    seconds = window.stop - window.start
    count = min(parts, seconds)
    return [CreateWindow(window.start + index * seconds // count,
                         window.start + (index + 1) * seconds // count) for index in range(count)]


@dataclass(frozen=True)
class CsvContract:
    # Explicit mapping from a qualified real CSV header to a canonical field.
    columns: dict[str, str]
    status_values: dict[str, str]
    datetime_format: str | None = None
    naive_timezone: object | None = None
    delimiter: str = ','

    def validate(self):
        required = CSV_REQUIRED_FIELDS
        assigned = {'driver_id', 'driver_name', 'rider_id', 'rider_name'}
        allowed = CSV_ALLOWED_FIELDS
        values = list(self.columns.values())
        if not required.issubset(values) or not assigned.intersection(values) or len(values) != len(set(values)) or not set(values).issubset(allowed):
            raise ValueError('CSV column contract must prove status/station/time/assignment and exclude customer PII')
        if not self.status_values or set(self.status_values.values()) != {'1'}:
            raise ValueError('Only qualified LMHub_Received status mappings are allowed')
        if len(self.delimiter) != 1:
            raise ValueError('Invalid CSV delimiter')


def csv_timestamp(value, contract):
    value = value.strip()
    if value.isdigit():
        number = int(value)
        if not 946684800 <= number <= 4102444800:
            raise ExportIncomplete('CSV epoch must be seconds, not milliseconds or an ambiguous date')
        return number
    try:
        parsed = datetime.strptime(value, contract.datetime_format) if contract.datetime_format else datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            if contract.naive_timezone is None:
                raise ValueError('Timezone missing')
            parsed = parsed.replace(tzinfo=contract.naive_timezone)
        return int(parsed.timestamp())
    except (ValueError, OverflowError):
        raise ExportIncomplete('CSV date/time does not match the qualified format and timezone') from None


def parse_delivery_csv(content: bytes, contract: CsvContract, window: CreateWindow, station_id: str):
    contract.validate()
    if not isinstance(content, bytes) or not content or len(content) > 64_000_000:
        raise ExportIncomplete('CSV is empty or exceeds the bounded download size')
    try:
        text = content.decode('utf-8-sig', errors='strict')
    except UnicodeDecodeError:
        raise ExportIncomplete('CSV must be valid UTF-8 / UTF-8 BOM') from None
    if '\x00' in text or text.lstrip().startswith(('<', '{', '[', 'PK')):
        raise ExportIncomplete('Expected CSV, received HTML/JSON/archive or binary content')
    reader = csv.DictReader(io.StringIO(text, newline=''), delimiter=contract.delimiter, strict=True)
    headers = reader.fieldnames
    if not headers or len(headers) != len(set(headers)) or not set(contract.columns).issubset(headers):
        raise ExportIncomplete('CSV schema is missing/duplicated; no partial snapshot may be published')
    rows = []
    try:
        for source in reader:
            if None in source or any(value is None for value in source.values()):
                raise ExportIncomplete('CSV record width differs from the header')
            row = {field: source[header].strip() for header, field in contract.columns.items()}
            if not row['shipment_id'] or row['current_station_id'] != str(station_id):
                raise ExportIncomplete('CSV contains an absent shipment key or another current station')
            if row['order_status'] not in contract.status_values:
                raise ExportIncomplete('CSV contains an order outside the Delivery Backlog status filter')
            row['order_status'] = contract.status_values[row['order_status']]
            for key in ('create_time', 'current_station_received_time'):
                row[key] = csv_timestamp(row[key], contract)
            if not window.start <= row['create_time'] < window.stop:
                raise ExportIncomplete('Order create_time is outside the requested half-open interval')
            rows.append(row)
            if len(rows) > 10000:
                raise ExportIncomplete('CSV exceeds the documented 10000 data-row cap')
    except csv.Error:
        raise ExportIncomplete('Malformed CSV; keep the previous snapshot') from None
    return rows


@dataclass
class ExportSlice:
    rows: list[dict]
    expected_unique: int | None
    task_id: int
    truncated: bool = False


def unique_shipments(rows):
    result = {}
    for row in rows:
        key = row.get('shipment_id')
        if not key:
            raise ExportIncomplete('Missing shipment identity')
        if key in result and result[key] != row:
            raise ExportIncomplete('Conflicting versions of a shipment; a complete snapshot is unproven')
        result[key] = row
    return result


def collect_delivery_exports(window, fetch_slice, *, expected_unique=None, initial_parts=10,
                             checkpoint=None, max_tasks=128, max_rows=500000, cancelled=lambda: False,
                             time_field='create_time', row_cap=10000):
    """Serial bounded exports; callers own persisted task association, polling and I/O.

    A CSV below the cap still needs an independent unique source count. The cap
    includes all physical data rows before deduplication. No unsupported API
    boundary semantics or export creation payload are inferred here.
    """
    if time_field not in ('create_time','received_time') or (row_cap is not None and (type(row_cap) is not int or row_cap<1)):
        raise ValueError('Qualified Delivery time field and task cap required')
    initial = initial_create_windows(window, initial_parts)
    pending, records, leaves, attempts = list(reversed(initial)), {}, [], 0
    fetch_calls, resumed = 0, 0
    while pending:
        if cancelled():
            raise ExportIncomplete('Delivery export cancelled before publication')
        current = pending.pop()
        attempts += 1
        if attempts > max_tasks:
            raise ExportIncomplete('Bounded export task budget exhausted; keep the previous snapshot')
        result = checkpoint.get(current) if checkpoint is not None else None
        cached = result is not None
        if cached:
            resumed += 1
        else:
            result = fetch_slice(current)
            fetch_calls += 1
        if not isinstance(result, ExportSlice) or type(result.task_id) is not int or result.task_id <= 0:
            raise ExportIncomplete('Export must be associated with a validated exact task')
        unique = unique_shipments(result.rows)
        if any(type(row.get(time_field)) is not int or not current.start <= row[time_field] < current.stop for row in unique.values()):
            raise ExportIncomplete('Export '+time_field+' does not match its window')
        total = result.expected_unique
        if total is not None and (type(total) is not int or total < 0 or total < len(unique)):
            raise ExportIncomplete('Independent source count is invalid or changed')
        if (row_cap is not None and len(result.rows) >= row_cap) or result.truncated or (total is not None and total > len(unique)):
            if not cached and checkpoint is not None:
                checkpoint.put(current, result)
            left, right = current.split()
            pending.extend([right, left])
            continue
        if total is None or len(unique) != total:
            raise ExportIncomplete('Below-cap CSV alone is not proof of completeness')
        if not cached and checkpoint is not None:
            checkpoint.put(current, result)
        for key, row in unique.items():
            if key in records and records[key] != row:
                raise ExportIncomplete('Shipment changed across export partitions')
            records[key] = row
        if len(records) > max_rows:
            raise ExportIncomplete('Delivery export memory/row budget exhausted')
        leaves.append({'start': current.start, 'stop': current.stop, 'task_id': result.task_id, 'unique_rows': total, 'csv_rows': len(result.rows)})
    if expected_unique is not None and len(records) != expected_unique:
        raise ExportIncomplete('Whole-window count differs from the export union; keep the old snapshot')
    return list(records.values()), {'source_complete': True, 'task_attempts': attempts,
        'initial_windows': len(initial), 'fetch_calls': fetch_calls, 'resumed_windows': resumed,
        'leaf_windows': leaves, 'unique_rows': len(records)}


def task_condition_fingerprint(condition):
    return hashlib.sha256(json.dumps(condition, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
