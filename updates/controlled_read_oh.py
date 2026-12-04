"""Minimal read-only probe; print derived checks, never recipient payload/IDs/names."""
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from sdd_data.config import Settings
from sdd_data.onhold_daily import OnholdClient, load_station_riders, select_onhold_rider, current_station_matches
from sdd_data.transform import as_datetime

logging.disable(logging.CRITICAL)
result = {}
client = None
try:
    settings = Settings.load()
    client = OnholdClient(settings)
    events = client.recipient_onhold('VN265806086566J')
    result['recipient_read'] = 'success'
    result['event_count'] = len(events)
    result['sequence_numeric'] = all(str(e.get('sequence', '')).isdigit() for e in events if isinstance(e, dict))
    roster = load_station_riders(settings)
    result['roster_read'] = 'success'
    result['events_with_roster_driver'] = sum(str(e.get('driver_id')) in roster for e in events if isinstance(e, dict))
    # A single exact-ID lookup, never scan the hub or write a snapshot.
    data = client.post({'shipment_id': 'VN265806086566J', 'count': 1, 'page_no': 1})
    rows = [r for r in data['list'] if r.get('shipment_id') == 'VN265806086566J']
    result['source_total'] = int(data['total'])
    result['source_exact_match'] = len(rows) == 1
    if len(rows) == 1:
        row = rows[0]
        result['current_station'] = current_station_matches(row, settings.station_id, '52-HCM SDD-01 Hub')
        day = as_datetime(row.get('delivering_time'))
        result['source_has_delivery_time'] = day is not None
        result['source_in_oh_status_scope'] = str(row.get('order_status')) in ('1', '5')
        try:
            selected = select_onhold_rider(events, row)
            result['exact_ctime_selection'] = 'success'
            result['selected_driver_in_roster'] = selected['driver_id'] in roster
            result['matching_ctime_events'] = sum(as_datetime(e.get('ctime')) == as_datetime(row.get('on_hold_time') or row.get('onhold_time')) for e in events)
        except Exception as error:
            result['exact_ctime_selection'] = 'failed'
            result['selection_error_type'] = type(error).__name__
except Exception as error:
    result['read_error_type'] = type(error).__name__
    # Do not print exception text: HTTP/auth exceptions can carry sensitive URLs.
finally:
    if client:
        client.close()
print(json.dumps(result, sort_keys=True))
