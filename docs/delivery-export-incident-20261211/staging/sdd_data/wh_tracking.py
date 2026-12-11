"""WH High Value/iPhone tracking from spx_sheet_worker, without Sheet writes."""
import argparse
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import logging
from pathlib import Path
import time
import requests

from .clients import AuthenticationError, SpxClient, WebsiteStore, load_coverage
from .config import ROOT, Settings
from .onhold_daily import first, REASONS
from .pickup_cache import read_cache, write_cache
from .runner import configure_logging
from .transform import TZ, as_datetime, match_zone, operating_area

TRACKING_INFO = 'https://spx.shopee.vn/api/fleet_order/order/detail/tracking_info'
SOC_RETURNED = '6'
SOC_RETURNED_CODES = ('6', '58')
STATUSES = {
    '0': 'Created', '1': 'LMhub_received', '2': 'Delivering', '4': 'Delivered',
    '5': 'Onhold', '7': 'SOC_pendingReceive',
    **{code: 'return_SOC_Returned' for code in SOC_RETURNED_CODES},
}


def order_id(row):
    return first(row, 'shipment_id', 'sls_tracking_number').upper()


def pending_receive_timestamp(events):
    return tracking_timestamp(events, '7', 'Parcel pending inbound')


def tracking_timestamp(events, status, message=None):
    pending, timestamps = list(events), []
    while pending:
        event = pending.pop()
        if not isinstance(event, dict):
            continue
        for key in ('children', 'event_children'):
            if isinstance(event.get(key), list):
                pending.extend(event[key])
        if str(event.get('status')) == status or (message and event.get('message') == message):
            value = as_datetime(event.get('timestamp'))
            if value:
                timestamps.append(value)
    return max(timestamps).isoformat() if timestamps else None


class WhClient(SpxClient):
    def payload(self, api, page=1, active_only=False):
        return {'count': 24, 'high_value': 1, 'page_no': page, 'pickup_station_ids': '5521',
                **({'current_station_ids': self.settings.station_id, 'order_status': '1,2,5' if active_only else '1,2,5,4'}
                   if api == 1 else {'station_ids': self.settings.station_id, 'order_status': '0,7,' + ','.join(SOC_RETURNED_CODES)})}

    def fetch_api(self, api, active_only=False):
        allowed = set(self.payload(api, active_only=active_only)['order_status'].split(','))
        day = getattr(self, 'day', None)
        cache = getattr(self, 'cache', None)
        past_delivered = set(cache.get('known_past_delivered', [])) if cache else set()
        for attempt in range(2):
            rows, seen, total, valid = [], set(), None, True
            hit_past_delivered = False
            for page in range(1, 501):
                data = self.post(self.payload(api, page, active_only))
                raw_total = data['total']
                if isinstance(raw_total, bool) or not str(raw_total).isdigit():
                    raise RuntimeError('WH: tổng SPX không hợp lệ; giữ snapshot cũ.')
                if total is None:
                    total = int(raw_total)
                if total != int(raw_total):
                    valid = False
                    break
                batch = data['list']
                ids = [order_id(row) for row in batch]
                if any(str(row.get('order_status')) not in allowed for row in batch):
                    raise RuntimeError('WH: API trả sai nhóm trạng thái; giữ snapshot cũ.')
                if not all(ids) or len(ids) != len(set(ids)) or seen.intersection(ids):
                    valid = False
                    break
                seen.update(ids)

                if api == 1 and day is not None:
                    for row in batch:
                        sid = order_id(row)
                        is_delivered = str(row.get('order_status')) == '4'
                        if is_delivered:
                            deliv_dt = as_datetime(row.get('delivered_time'))
                            if (deliv_dt and deliv_dt.date() < day) or sid in past_delivered:
                                hit_past_delivered = True
                                past_delivered.add(sid)
                                continue
                        rows.append(row)
                    if hit_past_delivered:
                        valid = True
                        break
                else:
                    rows.extend(batch)

                if len(rows) >= total or not batch:
                    valid = len(rows) == total
                    break
            else:
                valid = hit_past_delivered
            if valid:
                if cache is not None:
                    cache['known_past_delivered'] = past_delivered
                if hit_past_delivered:
                    # Older deliveries may appear before active orders on later pages.
                    active = {order_id(row): row for row in self.fetch_api(1, active_only=True)}
                    active.update((order_id(row), row) for row in rows if str(row.get('order_status')) == '4')
                    return list(active.values())
                return rows
            logging.warning('WH API%s phân trang không ổn định (%s/%s đơn); chia theo thời gian tạo.', api, len(rows), total)
            if total is not None:
                partitioned = self.fetch_window(api, 0, int(datetime.now(TZ).timestamp()), active_only)
                ids = [order_id(row) for row in partitioned]
                if len(ids) == total and all(ids) and len(set(ids)) == total and all(str(r.get('order_status')) in allowed for r in partitioned):
                    return partitioned
        raise RuntimeError('WH: không xác minh được đủ trang/mã đơn; giữ snapshot cũ.')

    def fetch_window(self, api, start, end, active_only=False):
        payload = {**self.payload(api, active_only=active_only), 'count': 100, 'create_time': f'{start},{end}'}
        data = self.post(payload)
        total, rows = int(data['total']), list(data['list'])
        if total < 0 or len(rows) > total:
            raise RuntimeError('WH: tổng khoảng thời gian không hợp lệ.')
        if any(not (created := as_datetime(r.get('create_time'))) or not start <= int(created.timestamp()) <= end for r in rows):
            raise RuntimeError('WH: API không tuân thủ khoảng thời gian tạo.')
        if total > len(rows):
            if start < end:
                middle = (start + end) // 2
                return self.fetch_window(api, start, middle, active_only) + self.fetch_window(api, middle + 1, end, active_only)
            if total > 10000 or not rows:
                raise RuntimeError('WH: một giây vượt giới hạn phân trang.')
            size = len(rows)
            for page in range(2, (total + size - 1) // size + 1):
                batch = self.post({**payload, 'page_no': page})
                if int(batch['total']) != total:
                    raise RuntimeError('WH: tổng trong một giây thay đổi.')
                rows.extend(batch['list'])
        ids = [order_id(row) for row in rows]
        if len(rows) != total or not all(ids) or len(set(ids)) != total:
            raise RuntimeError('WH: thiếu/trùng đơn trong khoảng thời gian.')
        return rows

    def tracking(self, sid):
        events = self.tracking_events(sid)
        received = tracking_timestamp(events, '8')
        if received and hasattr(self, 'cache'):
            self.cache.setdefault('soc_received', {})[sid] = received
        return pending_receive_timestamp(events)

    def tracking_events(self, sid):
        from .retry import RETRYABLE_HTTP, wait_before_retry
        for attempt in range(3):
            try:
                response = self.session().get(TRACKING_INFO, params={'shipment_id': sid}, timeout=30, allow_redirects=False)
            except requests.RequestException:
                if attempt == 2:
                    raise RuntimeError('WH: không đọc được lịch sử tracking.') from None
                wait_before_retry(attempt)
                continue
            if response.status_code in (401, 403) or 300 <= response.status_code < 400:
                raise AuthenticationError('WH: phiên SPX không hợp lệ.')
            if response.status_code in RETRYABLE_HTTP and attempt < 2:
                wait_before_retry(attempt, response)
                continue
            if response.status_code != 200:
                raise RuntimeError(f'WH tracking: HTTP {response.status_code}; giữ snapshot cũ.')
            try:
                body = response.json()
            except ValueError:
                raise RuntimeError('WH tracking không trả JSON hợp lệ.') from None
            if not isinstance(body, dict):
                raise RuntimeError('WH tracking sai cấu trúc.')
            if str(body.get('retcode')) == '90309999':
                if attempt < 2:
                    wait_before_retry(attempt, response)
                    continue
                raise RuntimeError('WH tracking: SPX giới hạn tần suất (90309999).')
            if body.get('retcode') in (401, 403, '401', '403') or body.get('is_login') is False:
                raise AuthenticationError('WH: phiên SPX hết hạn.')
            data = body.get('data')
            if body.get('retcode') not in (0, '0') or not isinstance(data, dict) or not isinstance(data.get('tracking_list'), list):
                raise RuntimeError('WH: thiếu lịch sử tracking; giữ snapshot cũ.')
            if data.get('shipment_id') and str(data['shipment_id']).upper() != sid:
                raise RuntimeError('WH: lịch sử thuộc mã đơn khác.')
            return data['tracking_list']


def build_rows(orders, mapping, day, *, authoritative_mapping=False):
    result, seen = [], set()
    for order in orders:
        sid = order_id(order)
        if not sid or sid in seen:
            raise ValueError('WH: mã đơn thiếu hoặc trùng.')
        seen.add(sid)
        raw_status = str(order.get('order_status'))
        if raw_status not in STATUSES:
            raise ValueError('WH: trạng thái không hợp lệ.')
        stamps = {}
        fields = {'created_at': ('create_time',), 'received_at': ('receive_time',), 'delivering_at': ('delivering_time',),
                  'delivered_at': ('delivered_time',), 'onhold_at': ('on_hold_time', 'onhold_time')}
        for name, keys in fields.items():
            raw = next((order.get(k) for k in keys if order.get(k) not in (None, '', 0, '0')), None)
            value = as_datetime(raw)
            if raw is not None and value is None:
                raise ValueError(f'WH: timestamp {name} không hợp lệ.')
            stamps[name] = value.isoformat() if value else None
        # p1_data: delivered timestamp blank or today in Vietnam.
        if stamps['delivered_at'] and as_datetime(order['delivered_time']).date() != day:
            continue
        if raw_status == '4' and not stamps['delivered_at']:
            raise ValueError('WH: Delivered thiếu thời gian giao; giữ snapshot cũ.')
        zone = first(order, 'zone_id', 'zone_name', 'receiver_zone_id', 'buyer_zone_id')
        district = first(order, 'buyer_addr_district', 'receiver_district_name', 'buyer_district_name', 'delivery_district_name', 'district_name')
        ward = first(order, 'lowest_buyer_address_name', 'receiver_ward_name', 'buyer_ward_name', 'delivery_ward_name', 'ward_name')
        _, info = match_zone(zone, mapping, ward_hint=ward, district_hint=district)
        district, ward = info.get('district') or district, info.get('old_ward') or info.get('ward') or ward
        area = (info.get('area') if authoritative_mapping
                else operating_area(district, ward, info.get('ward', ''), info.get('area', '')))
        attempts = first(order, 'on_hold_times', 'onhold_times', 'hold_times', 'onHoldTimes', 'onHold_times')
        if attempts and not attempts.isdigit():
            raise ValueError('WH: số lần giao không hợp lệ.')
        reason = first(order, 'on_hold_reason', 'onhold_reason')
        result.append({'shipment_id': sid, 'tracking_number': first(order, 'sls_tracking_number') or sid,
                       'raw_status': STATUSES[raw_status], 'area': area or 'UNRESOLVED', 'district': district, 'ward': ward, 'zone': zone,
                       'driver_id': first(order, 'driver_id', 'rider_id'), 'driver_name': first(order, 'driver_name'),
                       'attempt': int(attempts) if attempts else None,
                       'onhold_reason': f'{reason} - {REASONS[reason]}' if reason in REASONS else reason, **stamps})
    return result


def load_wh_cache(path, day):
    data = read_cache(path)
    cached_day = data.get('day')
    past = set(data.get('known_past_delivered', []))
    if cached_day and cached_day != day.isoformat():
        past.update(data.get('delivered_today', {}).keys())
    return {
        'day': day.isoformat(),
        'soc_pending': data.get('soc_pending', {}),
        'soc_received': data.get('soc_received', {}),
        'soc_returned': data.get('soc_returned', {}),
        'known_past_delivered': past,
        'delivered_today': data.get('delivered_today', {}) if cached_day == day.isoformat() else {},
    }


def save_wh_cache(path, cache):
    payload = {
        'day': cache['day'],
        'soc_pending': cache.get('soc_pending', {}),
        'soc_received': cache.get('soc_received', {}),
        'soc_returned': cache.get('soc_returned', {}),
        'known_past_delivered': sorted(cache.get('known_past_delivered', set())),
        'delivered_today': cache.get('delivered_today', {}),
    }
    write_cache(path, payload)


def resolve_soc_returns(client, orders, cache, workers):
    returned = cache.setdefault('soc_returned', {})
    pending = cache.setdefault('soc_pending', {})
    ids = [order_id(order) for order in orders]
    missing = [sid for sid in ids if as_datetime(returned.get(sid)) is None]
    if missing:
        def milestones(sid):
            events = client.tracking_events(sid)
            returned = max((stamp for code in SOC_RETURNED_CODES
                            if (stamp := tracking_timestamp(events, code))), default=None)
            return returned, pending_receive_timestamp(events), tracking_timestamp(events, '8')

        with ThreadPoolExecutor(max_workers=min(4, workers)) as pool:
            for sid, (stamp, inbound, received) in zip(missing, pool.map(milestones, missing)):
                if not stamp:
                    raise RuntimeError('WH: thiếu mốc hoàn SOC; giữ snapshot cũ.')
                returned[sid] = int(datetime.fromisoformat(stamp).timestamp())
                if inbound:
                    pending[sid] = inbound
                if received:
                    cache.setdefault('soc_received', {})[sid] = received
    return returned


def load_wh_coverage(settings, root):
    source=Path(root)/'config'/'mappings'/'wh-coverage.csv'
    if source.is_file():
        from .coverage_aliases import alias_coverage
        with source.open(encoding='utf-8-sig',newline='') as handle:
            values=list(csv.reader(handle))
        mapping=alias_coverage(values,prefer_source_area=True)
        logging.info('WH coverage: local CSV, rows=%s aliases=%s',len(values)-1,len(mapping))
        return mapping,True
    return load_coverage(settings,cache_dir=Path(root)/'data'),False


def normalized_driver_id(value):
    code=str(value or '').strip()
    return str(int(code)) if code.isascii() and code.isdigit() and int(code)>0 else None


class WhRiderStore(WebsiteStore):
    tables=('riders',)


def load_wh_rider_areas(settings):
    store=WhRiderStore(settings)
    candidates={}
    try:
        offset=0
        while True:
            page=store.request('GET','riders',{'select':'rider_code,kv','order':'id.asc',
                                            'offset':str(offset),'limit':'500'})
            if not isinstance(page,list) or any(not isinstance(row,dict) for row in page):
                raise RuntimeError('WH: invalid rider directory; retained previous snapshot.')
            for row in page:
                code=normalized_driver_id(row.get('rider_code'))
                if code:
                    candidates.setdefault(code,set()).add(row.get('kv'))
            if len(page)<500:break
            offset+=len(page)
        areas={code:next(iter(values)) for code,values in candidates.items()
               if len(values)==1 and next(iter(values)) in ('KV1','KV2','KV3','KV4','KV5')}
        if not areas:
            raise RuntimeError('WH: empty rider directory; retained previous snapshot.')
        return areas
    finally:
        store.session.close()


def assign_wh_rider_areas(rows,areas):
    """Only resolve missing geography by exact rider ID, never by rider name."""
    return [{**row,'area':areas[normalized_driver_id(row.get('driver_id'))]}
            if row.get('area') not in ('KV1','KV2','KV3','KV4','KV5')
            and normalized_driver_id(row.get('driver_id')) in areas else row for row in rows]


def prepare_wh(settings, root=ROOT):
    day = datetime.now(TZ).date()
    root = Path(root)
    station = ''.join(c for c in str(getattr(settings, 'station_id', 'default')) if c.isalnum() or c in ('-', '_')) or 'default'
    cache_path = root / 'data' / f'wh-tracking-{station}.json'
    cache = load_wh_cache(cache_path, day)
    mapping, authoritative = load_wh_coverage(settings,root)
    client = WhClient(settings)
    client.day = day
    client.cache = cache
    try:
        merged = {}
        for api in (1, 2):
            rows = client.fetch_api(api)
            logging.info('WH API%s: %s đơn.', api, len(rows))
            for row in rows:
                sid = order_id(row)
                if str(row.get('order_status')) in SOC_RETURNED_CODES:
                    merged[sid] = row
                else:
                    merged.setdefault(sid, row)
        returns = [row for row in merged.values() if str(row.get('order_status')) in SOC_RETURNED_CODES]
        returned_at = resolve_soc_returns(client, returns, cache, settings.workers)
        for row in returns:
            sid = order_id(row)
            if as_datetime(returned_at[sid]).date() != day:
                del merged[sid]
        rows = build_rows(list(merged.values()), mapping, day,authoritative_mapping=authoritative)
        if any(row['area']=='UNRESOLVED' for row in rows):
            rows=assign_wh_rider_areas(rows,load_wh_rider_areas(settings))
        soc_cache = cache.setdefault('soc_pending', {})
        missing_ids = [r['shipment_id'] for r in rows
                       if r['raw_status'] != STATUSES[SOC_RETURNED] and not soc_cache.get(r['shipment_id'])]
        if missing_ids:
            with ThreadPoolExecutor(max_workers=min(8, settings.workers)) as pool:
                fresh_stamps = list(pool.map(client.tracking, missing_ids))
            for sid, stamp in zip(missing_ids, fresh_stamps):
                if stamp:
                    soc_cache[sid] = stamp
        for row in rows:
            row['soc_pending_at'] = soc_cache.get(row['shipment_id'])
            row['soc_received_at'] = cache.get('soc_received', {}).get(row['shipment_id'])
        if datetime.now(TZ).date() != day:
            raise RuntimeError('WH: đổi ngày khi đang lấy dữ liệu; chạy lại.')
        delivered_today = cache.setdefault('delivered_today', {})
        for r in rows:
            if r.get('raw_status') == 'Delivered' and r.get('delivered_at'):
                delivered_today[r['shipment_id']] = r
        save_wh_cache(cache_path, cache)
        logging.info('WH: %s đơn, %s chưa rõ KV; không lưu payload raw.', len(rows), sum(r['area'] == 'UNRESOLVED' for r in rows))
        return rows, datetime.now(TZ)
    finally:
        client.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true', required=True)
    parser.parse_args()
    configure_logging()
    prepare_wh(Settings.load())
