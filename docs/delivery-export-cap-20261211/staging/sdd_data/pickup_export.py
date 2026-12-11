"""Qualification-only SPX Pickup CSV/XLSX planner. Not wired into a publisher or daemon.

Order create_time is the partition key. Intervals are half-open epoch seconds;
the API adapter must prove its boundary translation.
"""
from dataclasses import dataclass
import csv
import io

from .delivery_export import CreateWindow, ExportIncomplete, ExportSlice, initial_create_windows, task_condition_fingerprint

# Pickup backlog key is tracking/order identity; status/create_time/point are required.
# station_id may be absent in real pickup_order export (task 26128463 evidence) but the
# qualified task condition/scope must prove station; parser fills station_id from scope.
CSV_REQUIRED_FIELDS = {'tracking_id', 'create_time', 'order_status', 'pickup_point_id'}
CSV_ALLOWED_FIELDS = CSV_REQUIRED_FIELDS | {
    'pickup_station_id', 'shipment_id', 'sls_tracking_number', 'pickup_station_name', 'pickup_point_name',
    'pickup_point_district', 'district', 'full_address', 'driver_id', 'driver_name',
    'pickup_attempts', 'pickup_on_hold_reason', 'pickup_on_hold_reason_name',
    'on_hold_reason', 'driver_pickedup_time', 'zone_name', 'pickup_zone_name',
    'ctime', 'status', 'buyer_sort_code', 'pickup_time', 'dc_receive_time', 'assigned_time',
    'pickup_task_number', 'shop_id', 'state', 'seller_ward', 'seller_town', 'seller_postcode',
    'pickup_service_type', 'manual_pupg', 'mapped_pupg', 'seller_name', 'shopee_order_sn',
}


@dataclass(frozen=True)
class PickupCsvContract:
    columns: dict[str, str]
    status_values: dict[str, str]
    datetime_format: str | None = None
    naive_timezone: object | None = None
    delimiter: str = ','

    def validate(self):
        values = list(self.columns.values())
        if not CSV_REQUIRED_FIELDS.issubset(values) or len(values) != len(set(values)) or not set(values).issubset(CSV_ALLOWED_FIELDS):
            raise ValueError('Pickup CSV column contract must prove identity/status/create_time/point and exclude unknown fields')
        if not self.status_values or not set(self.status_values.values()).issubset({'0', '2'}):
            raise ValueError('Only qualified pickup backlog status mappings are allowed')
        if len(self.delimiter) != 1:
            raise ValueError('Invalid CSV delimiter')


def csv_timestamp(value, contract):
    value = str(value).strip()
    if value.isdigit():
        number = int(value)
        if not 946684800 <= number <= 4102444800:
            raise ExportIncomplete('CSV epoch must be seconds, not milliseconds or an ambiguous date')
        return number
    from datetime import datetime
    try:
        parsed = datetime.strptime(value, contract.datetime_format) if contract.datetime_format else datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            if contract.naive_timezone is None:
                raise ExportIncomplete('Timezone missing for naive pickup export datetime')
            parsed = parsed.replace(tzinfo=contract.naive_timezone)
        return int(parsed.timestamp())
    except (ValueError, OverflowError):
        raise ExportIncomplete('CSV date/time does not match the qualified format and timezone') from None


def _xlsx_rows(content: bytes):
    import zipfile
    from xml.etree import ElementTree as ET
    try:
        x = zipfile.ZipFile(io.BytesIO(content))
    except Exception:
        raise ExportIncomplete('Malformed XLSX container') from None
    ns = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    strings = []
    if 'xl/sharedStrings.xml' in x.namelist():
        ss = ET.fromstring(x.read('xl/sharedStrings.xml'))
        for si in ss.findall('m:si', ns):
            strings.append(''.join((n.text or '') for n in si.findall('.//m:t', ns)))
    if 'xl/worksheets/sheet1.xml' not in x.namelist():
        raise ExportIncomplete('XLSX is missing sheet1')
    sheet = ET.fromstring(x.read('xl/worksheets/sheet1.xml'))
    rows = sheet.findall('.//m:sheetData/m:row', ns)
    if not rows:
        raise ExportIncomplete('XLSX is missing header row')
    headers = []
    for cell in rows[0].findall('m:c', ns):
        t = cell.get('t')
        v = cell.find('m:v', ns)
        if t == 's' and v is not None and v.text is not None:
            headers.append(strings[int(v.text)])
        else:
            is_el = cell.find('m:is', ns)
            headers.append(''.join((n.text or '') for n in is_el.findall('.//m:t', ns)) if is_el is not None else (v.text if v is not None else ''))
    out = []
    for row in rows[1:]:
        row_vals = {}
        for cell in row.findall('m:c', ns):
            ref = cell.get('r', '')
            col = ''.join(ch for ch in ref if ch.isalpha())
            idx = 0
            for ch in col:
                idx = idx * 26 + (ord(ch) - 64)
            idx -= 1
            t = cell.get('t')
            v = cell.find('m:v', ns)
            if t == 's' and v is not None and v.text is not None:
                val = strings[int(v.text)]
            else:
                is_el = cell.find('m:is', ns)
                val = ''.join((n.text or '') for n in is_el.findall('.//m:t', ns)) if is_el is not None else (v.text if v is not None else '')
            row_vals[idx] = val
        out.append({h: row_vals.get(i, '') for i, h in enumerate(headers)})
    return headers, out


def parse_pickup_export_content(content: bytes, contract: PickupCsvContract, window: CreateWindow, station_id: str):
    contract.validate()
    if not isinstance(content, bytes) or not content or len(content) > 64_000_000:
        raise ExportIncomplete('Export file is empty or exceeds the bounded download size')
    # Real pickup export can be a direct XLSX workbook or a ZIP containing XLSX/CSV parts.
    if content.startswith(b'PK'):
        import zipfile
        try:
            z = zipfile.ZipFile(io.BytesIO(content))
            names = [n for n in z.namelist() if not n.endswith('/')]
        except Exception:
            raise ExportIncomplete('Malformed ZIP/XLSX export container') from None
        if not names:
            raise ExportIncomplete('ZIP export contains no files')
        # Direct XLSX workbook.
        if 'xl/worksheets/sheet1.xml' in names:
            headers, rows = _xlsx_rows(content)
            return _normalize_pickup_rows(rows, headers, contract, window, station_id)
        rows = []
        headers = None
        for name in names:
            body = z.read(name)
            if name.lower().endswith('.xlsx') or body.startswith(b'PK'):
                part_headers, part_rows = _xlsx_rows(body)
            else:
                part_headers, part_rows = _parse_pickup_csv_text(body, contract)
            if headers is None:
                headers = part_headers
            elif headers != part_headers:
                raise ExportIncomplete('Export parts have inconsistent schemas')
            rows.extend(part_rows)
        return _normalize_pickup_rows(rows, headers, contract, window, station_id)
    return parse_pickup_csv(content, contract, window, station_id)


def _parse_pickup_csv_text(content: bytes, contract: PickupCsvContract):
    try:
        text = content.decode('utf-8-sig', errors='strict')
    except UnicodeDecodeError:
        raise ExportIncomplete('CSV must be valid UTF-8 / UTF-8 BOM') from None
    reader = csv.DictReader(io.StringIO(text, newline=''), delimiter=contract.delimiter, strict=True)
    headers = reader.fieldnames
    if not headers:
        raise ExportIncomplete('CSV is missing header row')
    rows = []
    try:
        for source in reader:
            rows.append(dict(source))
    except csv.Error:
        raise ExportIncomplete('Malformed CSV; keep the previous snapshot') from None
    return headers, rows


def _normalize_pickup_rows(source_rows, headers, contract: PickupCsvContract, window: CreateWindow, station_id: str):
    if not headers or len(headers) != len(set(headers)) or not set(contract.columns).issubset(set(headers)):
        raise ExportIncomplete('Export schema is missing/duplicated; no partial snapshot may be published')
    rows = []
    for source in source_rows:
        if any(value is None for value in source.values()):
            raise ExportIncomplete('Export record width differs from the header')
        row = {field: str(source.get(header, '')).strip() for header, field in contract.columns.items()}
        key = row.get('tracking_id') or row.get('shipment_id') or row.get('sls_tracking_number')
        if not key:
            raise ExportIncomplete('Export contains an absent pickup record key')
        row['tracking_id'] = key
        station = row.get('pickup_station_id')
        if station not in (None, '') and str(station) != str(station_id):
            raise ExportIncomplete('Export contains another pickup station')
        if station in (None, ''):
            # Real pickup_order export omits station id; caller's qualified condition/scope must prove station.
            row['pickup_station_id'] = str(station_id)
        if row['order_status'] not in contract.status_values:
            raise ExportIncomplete('Export contains an order outside the Pickup Backlog status filter')
        row['order_status'] = contract.status_values[row['order_status']]
        row['create_time'] = csv_timestamp(str(row['create_time']), contract)
        if not window.start <= row['create_time'] < window.stop:
            raise ExportIncomplete('Order create_time is outside the requested half-open interval')
        rows.append(row)
        if len(rows) > 100000:
            raise ExportIncomplete('Export exceeds bounded row budget')
    return rows


def parse_pickup_csv(content: bytes, contract: PickupCsvContract, window: CreateWindow, station_id: str):
    contract.validate()
    if not isinstance(content, bytes) or not content or len(content) > 64_000_000:
        raise ExportIncomplete('CSV is empty or exceeds the bounded download size')
    try:
        text = content.decode('utf-8-sig', errors='strict')
    except UnicodeDecodeError:
        raise ExportIncomplete('CSV must be valid UTF-8 / UTF-8 BOM') from None
    if '\x00' in text or text.lstrip().startswith(('<', '{', '[')):
        raise ExportIncomplete('Expected CSV, received HTML/JSON/archive or binary content')
    if text.lstrip().startswith('PK'):
        raise ExportIncomplete('Expected CSV, received ZIP container')
    headers, rows = _parse_pickup_csv_text(content, contract)
    return _normalize_pickup_rows(rows, headers, contract, window, station_id)


def unique_pickup_rows(rows):
    result = {}
    for row in rows:
        key = row.get('tracking_id')
        if not key:
            raise ExportIncomplete('Missing pickup identity')
        if key in result and result[key] != row:
            raise ExportIncomplete('Conflicting versions of a pickup record; a complete snapshot is unproven')
        result[key] = row
    return result


def collect_pickup_exports(window, fetch_slice, *, expected_unique=None, initial_parts=10,
                           checkpoint=None, max_tasks=128, max_rows=500000, cancelled=lambda: False,
                           on_leaf_rows=None):
    """Serial bounded exports. Below-cap CSV still needs an independent unique count."""
    initial = initial_create_windows(window, initial_parts)
    pending, records, leaves, attempts = list(reversed(initial)), {}, [], 0
    fetch_calls, resumed = 0, 0
    while pending:
        if cancelled():
            raise ExportIncomplete('Pickup export cancelled before publication')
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
        unique = unique_pickup_rows(result.rows)
        if any(type(row.get('create_time')) is not int or not current.start <= row['create_time'] < current.stop for row in unique.values()):
            raise ExportIncomplete('Export order create_time does not match its window')
        total = result.expected_unique
        if total is not None and (type(total) is not int or total < 0 or total < len(unique)):
            raise ExportIncomplete('Independent source count is invalid or changed')
        if len(result.rows) >= 10000 or result.truncated or (total is not None and total > len(unique)):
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
                raise ExportIncomplete('Pickup record changed across export partitions')
            records[key] = row
        if len(records) > max_rows:
            raise ExportIncomplete('Pickup export memory/row budget exhausted')
        leaves.append({'start': current.start, 'stop': current.stop, 'task_id': result.task_id, 'unique_rows': total, 'csv_rows': len(result.rows)})
        if on_leaf_rows is not None:
            on_leaf_rows(list(unique.values()))
    if expected_unique is not None and len(records) != expected_unique:
        raise ExportIncomplete('Whole-window count differs from the export union; keep the old snapshot')
    return list(records.values()), {'source_complete': True, 'task_attempts': attempts,
        'initial_windows': len(initial), 'fetch_calls': fetch_calls, 'resumed_windows': resumed,
        'leaf_windows': leaves, 'unique_rows': len(records)}
