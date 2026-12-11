"""Read-only recheck of stored OH orders; source payloads remain in RAM."""
import json
import sys
from urllib.parse import urlparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, date
import time
from .config import Settings
from .onhold_daily import first, current_station_matches, load_station_riders, OnholdClient, select_onhold_rider
from .transform import as_datetime, TZ
from .wh_tracking import WhClient


def station_at_capture(events, captured):
    latest, stations = None, set()
    pending = list(events)
    while pending:
        event = pending.pop()
        if not isinstance(event, dict):
            continue
        for key in ('children', 'event_children'):
            if isinstance(event.get(key), list):
                pending.extend(event[key])
        stamp = as_datetime(event.get('timestamp'))
        station = str(event.get('station_id') or '')
        if not stamp or stamp > captured or not station.isdigit() or int(station) <= 0:
            continue
        if latest is None or stamp > latest:
            latest, stations = stamp, set()
        if stamp == latest:
            # Only physical receipt milestones establish station membership.
            stations.add(station if str(event.get('status')) in ('1','8','10','6','58') else None)
    return next(iter(stations)) if len(stations) == 1 else None


def recheck(settings, orders, day=None, progress=None):
    report_date = date.fromisoformat(day) if day else datetime.now(TZ).date()
    roster = load_station_riders(settings)
    def check(batch):
        client = OnholdClient(settings)
        tracking = None
        try:
            codes = [o['order_code'] for o in batch]
            body = client.post({'count': 24, 'page_no': 1, 'search_id_list': codes})
            if int(body['total']) != len(batch) or len(body['list']) != len(batch):
                raise RuntimeError('Incomplete OH lookup; no changes made.')
            matched = {}
            for row in body['list']:
                found = {first(row, 'shipment_id'), first(row, 'sls_tracking_number')} & set(codes)
                if len(found) != 1 or next(iter(found)) in matched:
                    raise RuntimeError('Ambiguous OH lookup; no changes made.')
                matched[next(iter(found))] = row
            results = []
            for order in batch:
                row = matched[order['order_code']]
                other = not current_station_matches(row, settings.station_id, '52-HCM SDD-01 Hub')
                received = as_datetime(row.get('current_station_received_time'))
                captured = datetime.fromisoformat(order['created_at'].replace('Z', '+00:00'))
                # A later transfer cannot establish station membership at capture time.
                proven = other and bool(received and received <= captured)
                event_code = None
                event_name = None
                held = (datetime.fromisoformat(order['onhold_at'].replace('Z', '+00:00'))
                        if order.get('onhold_at') else None)
                if other and held is None and order.get('hour') == -1:
                    # Legacy rows intentionally omitted onhold_at for a prior-day OH.
                    # The latest source OH must predate both report day and capture.
                    source_held = as_datetime(row.get('on_hold_time') or row.get('onhold_time'))
                    report_day = report_date if day else captured.astimezone(TZ).date()
                    if source_held and source_held <= captured and source_held.date() < report_day:
                        held = source_held
                if other and held is not None:
                    sid = first(row, 'shipment_id', 'sls_tracking_number')
                    history = client.recipient_onhold(sid)
                    time.sleep(0.35)
                    try:
                        event = select_onhold_rider(history, {'on_hold_time': held.timestamp()})
                        event_code = event['driver_id']
                        event_name = first(event, 'driver_name') or 'Chưa rõ rider'
                    except RuntimeError:
                        # Missing/ambiguous historical events cannot justify deleting a saved observation.
                        pass
                if other and not proven and event_code is not None and event_code not in roster:
                    if tracking is None:
                        tracking = WhClient(settings)
                    historical_station = station_at_capture(tracking.tracking_events(first(row,'shipment_id','sls_tracking_number')), captured)
                    proven = historical_station is not None and historical_station != str(settings.station_id)
                results.append({'order_key': order['order_key'], 'outside_roster': order['rider_code'] not in roster,
                                'other_station_now': other, 'other_station_at_capture': proven,
                                'unverified_event': proven and event_code is None,
                                'rider_update': ({'order_key':order['order_key'], 'rider_code':event_code,
                                                  'rider_name':event_name[:150]}
                                                 if event_code in roster and event_code != order['rider_code'] else None),
                                'remove': proven and event_code is not None and event_code not in roster})
            return results
        finally:
            client.close()
            if tracking is not None:
                tracking.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        results = []
        for batch in pool.map(check, [orders[i:i+24] for i in range(0,len(orders),24)]):
            results.extend(batch)
            if progress:
                progress(len(results), len(orders))
    return {'day': str(report_date), 'project': urlparse(settings.supabase_url).hostname.split('.')[0],
            'station': str(settings.station_id), 'checked': len(results),
            'outside_roster': sum(r['outside_roster'] for r in results),
            'other_station_now': sum(r['other_station_now'] for r in results),
            'uncertain_non_sdd': sum(r['outside_roster'] and r['other_station_now'] and not r['other_station_at_capture'] and not r['rider_update'] for r in results),
            'unverified_events': sum(r['unverified_event'] for r in results),
            'rider_updates': [r['rider_update'] for r in results if r['rider_update']],
            'remove_keys': [r['order_key'] for r in results if r['remove']]}


if __name__ == '__main__':
    try:
        import argparse
        parser = argparse.ArgumentParser()
        parser.add_argument('--day')
        args = parser.parse_args()
        print(json.dumps(recheck(Settings.load(), json.load(sys.stdin), args.day,
            lambda done,total: print(f'OH progress: {done}/{total}', file=sys.stderr, flush=True))))
    except Exception as error:
        if isinstance(error, RuntimeError) and str(error).startswith('OH '):
            print(str(error), file=sys.stderr)
        print('OH recheck failed; retained existing data. Check SPX session/connection.', file=sys.stderr)
        sys.exit(1)
