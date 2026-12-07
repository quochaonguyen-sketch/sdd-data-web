"""OH Delivery daily pivot. Order identifiers exist in RAM only; no raw artifacts."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
import logging
import hashlib
from .clients import SpxClient, WebsiteStore, AuthenticationError, load_coverage
from .retry import RETRYABLE_HTTP, wait_before_retry
from .auth import is_rate_limited
from .transform import TZ, as_datetime, match_zone, operating_area

REASONS = {'169': 'Recipient unavailable for parcel', '170': 'Recipient reschedule', '172': 'Recipient reject',
           '13': 'Buyer Never Place', '185': 'Insufficient time', '187': 'Severe weather',
           '180': 'Parcel lost', '182': 'Unable to Deliver', '184': 'Wrongly assigned'}
UNKNOWN = 'Chưa rõ KV'


def first(row, *keys):
    return next((str(row[k]).strip() for k in keys if row.get(k) is not None and str(row[k]).strip()), '')


def current_station_matches(row, station, home):
    station_id = first(row, 'current_station_id')
    return station_id == str(station) if station_id else first(row, 'current_station_name', 'station_name', 'current_station') == home


class OnholdRosterStore(WebsiteStore):
    tables = ('riders',)


def load_station_riders(settings):
    """The website's hub roster, using the same KV scope as pickup realtime.

    Keep inactive profiles: a rider may have gone inactive after the OH event.
    This database is single-hub; do not reuse its roster for a different station.
    """
    if str(settings.station_id) != '4232':
        raise RuntimeError('OH roster: website roster is scoped to hub 4232.')
    store = OnholdRosterStore(settings)
    try:
        codes, offset = set(), 0
        while True:
            page = store.request('GET', 'riders', {'select': 'rider_code,kv', 'order': 'id.asc',
                                 'offset': str(offset), 'limit': '500'})
            if not isinstance(page, list) or any(not isinstance(p, dict) for p in page):
                raise RuntimeError('OH roster: invalid page; keeping previous report.')
            for profile in page:
                code = first(profile, 'rider_code')
                if profile.get('kv') in settings.areas and code.isascii() and code.isdigit() and int(code) > 0:
                    codes.add(str(int(code)))
            if len(page) < 500:
                break
            offset += len(page)
        if not codes:
            raise RuntimeError('OH roster: no station driver IDs; keeping previous report.')
        return codes
    finally:
        store.session.close()


def select_onhold_rider(events, row):
    """Match the OH occurrence, never any historical rider who happens to be ours."""
    held = as_datetime(row.get('on_hold_time') or row.get('onhold_time'))
    if not isinstance(events, list) or not events or not held:
        raise RuntimeError('OH verification: missing On_Hold event; keeping previous report.')
    matches = []
    for event in events:
        if not isinstance(event, dict) or not as_datetime(event.get('ctime')):
            raise RuntimeError('OH verification: malformed On_Hold event; keeping previous report.')
        if as_datetime(event['ctime']) == held:
            matches.append(event)
    if not matches:
        raise RuntimeError('OH verification: no event matching on_hold_time; keeping previous report.')
    # Multiple records at the same timestamp need an explicit sequence ordering.
    if len(matches) > 1:
        sequences = [first(e, 'sequence') for e in matches]
        if any(not s.isascii() or not s.isdigit() for s in sequences):
            raise RuntimeError('OH verification: ambiguous event sequence; keeping previous report.')
        latest = max(map(int, sequences))
        matches = [e for e, s in zip(matches, sequences) if int(s) == latest]
    codes = {first(e, 'driver_id') for e in matches}
    if len(codes) != 1:
        raise RuntimeError('OH verification: conflicting event riders; keeping previous report.')
    code = codes.pop()
    if not code.isascii() or not code.isdigit() or int(code) <= 0:
        raise RuntimeError('OH verification: event has no driver ID; keeping previous report.')
    return {**matches[0], 'driver_id': str(int(code))}


def verify_external_riders(client, rows, settings, day):
    eligible = [row for row in rows if int(row.get('order_status') or 0) in (1, 5)
                and as_datetime(row.get('delivering_time'))
                and as_datetime(row['delivering_time']).date() == day]
    if not eligible:
        return {}
    roster = load_station_riders(settings)
    candidates, trusted = {}, {}
    for row in eligible:
        sid = first(row, 'shipment_id', 'sls_tracking_number').upper()
        if not sid:
            raise RuntimeError('OH verification: missing shipment ID.')
        raw = first(row, 'driver_id', 'rider_id', 'driverId')
        code = str(int(raw)) if raw.isascii() and raw.isdigit() and int(raw) > 0 else None
        # Being physically at our hub never makes an unknown/outside rider ours.
        if current_station_matches(row, settings.station_id, '52-HCM SDD-01 Hub') and code in roster:
            trusted[sid] = {'driver_id': code, 'driver_name': first(row, 'driver_name', 'rider_name', 'driverName')}
        else:
            candidates.setdefault(sid, row)
    if not candidates:
        return trusted
    def verify(item):
        sid, row = item
        event = select_onhold_rider(client.recipient_onhold(sid), row)
        return sid, event
    # Each shipment is fetched once per scan. No personal recipient payload is persisted.
    with ThreadPoolExecutor(max_workers=min(4, settings.workers)) as pool:
        verified = dict(pool.map(verify, candidates.items()))
    included = {sid: event for sid, event in verified.items() if event['driver_id'] in roster}
    logging.info('OH external rider verification: candidates=%s verified_station=%s outside_roster=%s',
                 len(candidates), len(included), len(verified)-len(included))
    return {**trusted, **included}


class OnholdClient(SpxClient):
    def recipient_onhold(self, sid):
        import requests
        url = 'https://spx.shopee.vn/api/fleet_order/order/detail/recipient_info'
        for attempt in range(3):
            try:
                response = self.session().get(url, params={'shipment_id': sid, 'station_type': 12},
                                              timeout=(10, 30), allow_redirects=False)
            except requests.RequestException:
                if attempt == 2:
                    raise RuntimeError('OH recipient_info: connection failed; keeping previous report.') from None
                wait_before_retry(attempt)
                continue
            if is_rate_limited(response):
                if attempt < 2:
                    wait_before_retry(attempt, response)
                    continue
                raise RuntimeError('OH recipient_info: rate limited (90309999); keeping previous report.')
            if response.status_code in (401, 403) or 300 <= response.status_code < 400:
                raise AuthenticationError('OH recipient_info: invalid SPX session.')
            if response.status_code in RETRYABLE_HTTP and attempt < 2:
                wait_before_retry(attempt, response)
                continue
            if response.status_code != 200:
                raise RuntimeError(f'OH recipient_info: HTTP {response.status_code}; keeping previous report.')
            try:
                body = response.json()
            except ValueError:
                raise RuntimeError('OH recipient_info: invalid JSON; keeping previous report.') from None
            if not isinstance(body, dict):
                raise RuntimeError('OH recipient_info: invalid response; keeping previous report.')
            if str(body.get('retcode')) == '90309999' and attempt < 2:
                wait_before_retry(attempt, response)
                continue
            if str(body.get('retcode')) == '90309999':
                raise RuntimeError('OH recipient_info: rate limited (90309999); keeping previous report.')
            if body.get('retcode') not in (0, '0') or body.get('is_login') is False:
                raise RuntimeError('OH recipient_info: unsuccessful retcode/session; keeping previous report.')
            data = body.get('data')
            recipient = data.get('recipient') if isinstance(data, dict) else None
            if not isinstance(recipient, dict) or not isinstance(recipient.get('On_Hold'), list):
                raise RuntimeError('OH recipient_info: missing On_Hold list; keeping previous report.')
            return recipient['On_Hold']

    def fetch(self, day):
        start = int(datetime.combine(day, time.min, TZ).timestamp())
        end = min(int((datetime.combine(day + timedelta(days=1), time.min, TZ)).timestamp()) - 1,
                  int(datetime.now(TZ).timestamp()))
        base = {'delivering_time': f'{start},{end}', 'order_status': '5,1', 'count': 200}
        if not getattr(self, 'overnight', False):
            base['on_hold_times'] = '1,10'
        else:
            base['order_status'] = '5,2'
            base['current_station_ids'] = self.settings.station_id
        # Changing OH statuses make offset pagination skip/duplicate rows even when
        # delivering_time is fixed. Read disjoint time buckets until each fits ONE
        # response. This is a complete scan, not a transactional SPX snapshot.
        base.pop('delivering_time')
        def read(left, right, depth=0):
            body = self.post({**base, 'page_no': 1, 'delivering_time': f'{left},{right}'})
            total, rows = int(body['total']), body['list']
            if total < 0:
                raise RuntimeError('Invalid OH source total')
            if total <= len(rows):
                if total != len(rows):
                    raise RuntimeError('Incomplete OH time bucket')
                return list(rows)
            if left >= right or depth >= 32:
                raise RuntimeError('OH vượt giới hạn một giây; giữ nguyên pivot cũ để tránh thiếu đơn.')
            middle = (left + right) // 2
            return read(left, middle, depth+1) + read(middle+1, right, depth+1)
        step = 7200
        bounds = [(left, min(end, left+step-1)) for left in range(start, end+1, step)]
        if getattr(self, 'overnight', False) and start > 0:
            bounds.insert(0, (0, start-1))
        with ThreadPoolExecutor(max_workers=min(6, self.settings.workers)) as pool:
            rows = [row for batch in pool.map(lambda b: read(*b), bounds) for row in batch]
        ids = [first(row, 'shipment_id', 'sls_tracking_number').upper() for row in rows]
        if not all(ids) or len(set(ids)) != len(ids):
            raise RuntimeError('OH thay đổi giữa các khung giờ; có đơn trùng hoặc thiếu định danh, giữ pivot cũ.')
        return rows



def aggregate(rows, mapping, day, station, home, *, include_previous=False, verified_riders=None, enforce_roster=False):
    counts, seen = Counter(), set()
    stats = {'input': len(rows), 'included': 0, 'excluded': 0, 'unmapped': 0}
    for row in rows:
        sid = first(row, 'shipment_id', 'sls_tracking_number').upper()
        if not sid:
            raise RuntimeError('OH thiếu định danh; không thể khử trùng an toàn.')
        if sid in seen:
            stats['excluded'] += 1
            continue
        seen.add(sid)
        status = int(row.get('order_status') or 0)
        delivered = as_datetime(row.get('delivering_time'))
        valid_day = delivered and (delivered.date() <= day if include_previous else delivered.date() == day)
        if status not in (1, 5) or not valid_day:
            stats['excluded'] += 1
            continue
        if enforce_roster and (verified_riders is None or sid not in verified_riders):
            stats['excluded'] += 1
            continue
        if not current_station_matches(row, station, home):
            if verified_riders is None:
                raise RuntimeError('OH verification required for external station; keeping previous report.')
            if sid not in verified_riders:
                stats['excluded'] += 1
                continue
        zone = first(row, 'zone_id', 'zone_name', 'receiver_zone_id', 'buyer_zone_id')
        district = first(row, 'buyer_addr_district', 'receiver_district_name', 'buyer_district_name', 'delivery_district_name')
        ward = first(row, 'lowest_buyer_address_name', 'receiver_ward_name', 'buyer_ward_name')
        _, info = match_zone(zone, mapping, ward_hint=ward, district_hint=district)
        # Coverage resolves old/new zone aliases to the web's current five areas.
        district = info.get('district') or district
        ward = info.get('old_ward') or info.get('ward') or ward
        area = operating_area(district, ward, info.get('ward', ''), info.get('area', ''))
        area = f'Khu vực {area[-1]}' if area in ('KV1','KV2','KV3','KV4','KV5') else UNKNOWN
        held = as_datetime(row.get('on_hold_time') or row.get('onhold_time'))
        hour = held.hour if held and held.date() == day else -1
        raw_reason = first(row, 'on_hold_reason', 'onhold_reason', 'on_hold_reason_code')
        # Numeric codes only; never persist arbitrary source strings containing PII.
        reason = raw_reason if raw_reason.isascii() and raw_reason.isdigit() and len(raw_reason) <= 6 else 'unknown'
        counts[(area, reason, hour, status)] += 1
        stats['included'] += 1
        stats['unmapped'] += area == UNKNOWN
    pivot = [{'area': a, 'reason': r, 'hour': h, 'status': s, 'orders': n}
             for (a, r, h, s), n in sorted(counts.items())]
    return pivot, stats


def prepare_onhold(settings, day):
    day = date.fromisoformat(day) if isinstance(day, str) else day
    if day > datetime.now(TZ).date():
        raise ValueError('OH không lấy ngày tương lai')
    mapping = load_coverage(settings)
    client = OnholdClient(settings)
    try:
        rows = client.fetch(day)
        verified = verify_external_riders(client, rows, settings, day)
        pivot, stats = aggregate(rows, mapping, day, settings.station_id, '52-HCM SDD-01 Hub', verified_riders=verified, enforce_roster=True)
        logging.info('OH pivot: input=%s included=%s excluded=%s unmapped=%s cells=%s',
                     stats['input'], stats['included'], stats['excluded'], stats['unmapped'], len(pivot))
        return pivot, stats
    finally:
        client.close()


def prepare_onhold_observations(settings, day, *, overnight=False, through_day=None):
    """Send only day-scoped digests and pivot dimensions, never source order JSON."""
    day = date.fromisoformat(day) if isinstance(day, str) else day
    if day != datetime.now(TZ).date():
        raise ValueError('OH lũy kế chỉ thu thập ngày hiện tại; không tái dựng lịch sử từ trạng thái hiện tại.')
    if through_day is not None and (not overnight or through_day > day):
        raise ValueError('Khoảng bổ sung chỉ dùng cho Overnight và không vượt ngày hiện tại.')
    started = datetime.now(TZ).isoformat()
    mapping = load_coverage(settings)
    client = OnholdClient(settings)
    client.overnight = overnight
    try:
        rows = client.fetch(through_day or day)
        verified = {} if overnight else verify_external_riders(client, rows, settings, day)
        events = []
        for row in rows:
            if overnight and (str(row.get('current_station_id') or '') != str(settings.station_id)
                              or first(row, 'driver_id', 'rider_id', 'driverId') in ('', '0', 'unknown')):
                continue
            if overnight:
                if str(row.get('order_status')) not in ('2', '5'):
                    continue
                # Internal cutoff code 1 means Delivering; SPX uses 2 (1 is hub received).
                row = {**row, 'order_status': 1 if str(row['order_status']) == '2' else 5}
            pivot, stats = aggregate([row], mapping, day, settings.station_id, '52-HCM SDD-01 Hub',
                                     include_previous=overnight, verified_riders=verified, enforce_roster=not overnight)
            if not stats['included']:
                continue
            cell = pivot[0]
            zone = first(row, 'zone_id', 'zone_name', 'receiver_zone_id', 'buyer_zone_id')
            district = first(row, 'buyer_addr_district', 'receiver_district_name', 'buyer_district_name', 'delivery_district_name')
            ward = first(row, 'lowest_buyer_address_name', 'receiver_ward_name', 'buyer_ward_name')
            _, info = match_zone(zone, mapping, ward_hint=ward, district_hint=district)
            sid = first(row, 'shipment_id', 'sls_tracking_number').upper()
            if sid in verified:
                row = {**row, 'driver_id': verified[sid]['driver_id'],
                       'driver_name': first(verified[sid], 'driver_name') or 'Chưa rõ rider'}
            tracking = first(row, 'sls_tracking_number', 'shipment_id').upper()
            order_code = (tracking or sid)[:100]
            events.append({
                'order_key': hashlib.sha256(f'oh-v1:{day}:{sid}'.encode()).hexdigest(),
                'order_code': order_code,
                **{k: cell[k] for k in ('area', 'reason', 'hour', 'status')},
                'reason_label': first(row, 'on_hold_reason__desc') or REASONS.get(cell['reason'], f'Unknown ({cell["reason"]})'),
                'district': (info.get('district') or district or 'Chưa rõ quận')[:150],
                'ward': (info.get('old_ward') or info.get('ward') or ward or 'Chưa rõ phường')[:150],
                'rider_code': first(row, 'driver_id', 'rider_id', 'driverId')[:100] or 'unknown',
                'rider_name': first(row, 'driver_name', 'rider_name', 'driverName')[:150] or 'Chưa rõ rider',
            })
            if overnight:
                events[-1]['delivering_at'] = as_datetime(row['delivering_time']).isoformat()
            elif cell['hour'] >= 0:
                held = as_datetime(row.get('on_hold_time') or row.get('onhold_time'))
                events[-1]['onhold_at'] = held.isoformat()
        logging.info('OH cumulative scan: input=%s eligible=%s excluded=%s', len(rows), len(events), len(rows)-len(events))
        return events, {'input':len(rows), 'excluded':len(rows)-len(events), 'scan_started_at':started}
    finally:
        client.close()
