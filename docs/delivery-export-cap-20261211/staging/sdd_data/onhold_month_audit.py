"""Resumable read-only OH audit. Persist selected event evidence, never recipient payloads."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import hashlib
import json
from pathlib import Path
import threading
import time

from .config import Settings
from .onhold_daily import OnholdClient, first, load_station_riders, select_onhold_rider
from .transform import TZ


def normalize_driver(value):
    text = str(value or '').strip()
    return str(int(text)) if text.isascii() and text.isdigit() and int(text) > 0 else None


def classify(order, events, roster):
    """The captured OH timestamp is mandatory; current assignment/station is irrelevant."""
    base = {'report_date': str(order['report_date'])[:10], 'order_key': order['order_key'],
            'order_code': order['order_code'], 'stored_rider': order['rider_code'],
            'captured_at': order['created_at'], 'onhold_at': order.get('onhold_at')}
    held = order.get('onhold_at')
    if not held:
        return {**base, 'decision': 'unverified', 'reason': 'missing_onhold_at'}
    stamp = datetime.fromisoformat(held.replace('Z', '+00:00'))
    captured = datetime.fromisoformat(order['created_at'].replace('Z', '+00:00'))
    if stamp.astimezone(TZ).date().isoformat() != base['report_date']:
        return {**base, 'decision': 'unverified', 'reason': 'event_outside_report_day'}
    if stamp > captured:
        return {**base, 'decision': 'unverified', 'reason': 'event_after_capture'}
    try:
        event = select_onhold_rider(events, {'on_hold_time': stamp.timestamp()})
    except RuntimeError:
        return {**base, 'decision': 'unverified', 'reason': 'missing_or_ambiguous_exact_event'}
    code = event['driver_id']
    return {**base, 'decision': 'rescue' if code in roster else 'exclude',
            'reason': 'exact_oh_event', 'event_rider': code,
            'event_ctime': event['ctime'], 'event_sequence': event.get('sequence'),
            'event_rider_name': str(event.get('driver_name') or '')[:150]}


class RateLimit:
    def __init__(self, interval):
        self.interval, self.lock, self.next = interval, threading.Lock(), 0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            delay = max(0, self.next - now)
            self.next = max(now, self.next) + self.interval
        if delay:
            time.sleep(delay)


def read_history(client, code):
    """Stored SLS aliases must resolve one-to-one to a canonical shipment ID."""
    try:
        return code, client.recipient_onhold(code)
    except RuntimeError:
        body=client.post({'count':24,'page_no':1,'search_id_list':[code]})
        if int(body['total'])!=1 or len(body['list'])!=1:
            raise RuntimeError('OH audit: ambiguous shipment lookup') from None
        row=body['list'][0]
        if code not in {first(row,'shipment_id'),first(row,'sls_tracking_number')}:
            raise RuntimeError('OH audit: lookup did not match stored order') from None
        sid=first(row,'shipment_id')
        if not sid or sid==code:
            raise RuntimeError('OH audit: no alternative shipment identity') from None
        return sid,client.recipient_onhold(sid)


def audit(directory, workers=4, interval=.25):
    snapshot_path = directory / 'snapshot.json'
    snapshot = json.loads(snapshot_path.read_text(encoding='utf-8-sig'))
    assert hashlib.sha256(snapshot_path.read_bytes()).hexdigest() == (directory/'snapshot.sha256').read_text()
    settings = Settings.load()
    roster = load_station_riders(settings)
    frozen = set(json.loads((directory/'roster-ids.json').read_text()))
    assert roster == frozen, 'Authoritative roster changed; review before continuing'
    cutoff = datetime.fromisoformat(snapshot['cutoff'].replace('Z', '+00:00'))
    groups, results = defaultdict(list), []
    for order in snapshot['tables']['onhold_daily_orders']:
        assert '2026-12-01' <= str(order['report_date'])[:10] <= '2026-12-07'
        if datetime.fromisoformat(order['created_at'].replace('Z', '+00:00')) > cutoff:
            continue
        code = normalize_driver(order['rider_code'])
        if code in roster:
            results.append({'report_date': str(order['report_date'])[:10], 'order_key': order['order_key'],
                            'order_code': order['order_code'], 'stored_rider': order['rider_code'],
                            'decision': 'keep', 'reason': 'authoritative_roster_id'})
        else:
            groups[order['order_code']].append(order)
    completed = {}
    cache = directory/'api-evidence.jsonl'
    if cache.exists():
        for line in cache.read_text(encoding='utf-8').splitlines():
            row = json.loads(line)
            # Retry connection/session failures on an explicit second run.
            if row.get('success'):
                completed[row['shipment_id']] = row
    limiter = RateLimit(interval)

    def read(sid):
        client = OnholdClient(settings)
        session = client.session()
        get = session.get
        post = session.post
        def paced(*args, **kwargs):
            limiter.wait()
            return get(*args, **kwargs)
        session.get = paced
        def paced_post(*args, **kwargs):
            limiter.wait()
            return post(*args, **kwargs)
        session.post = paced_post
        try:
            resolved,events = read_history(client,sid)
            # Only retain fields needed to prove a selected historical rider.
            evidence = [({k: event.get(k) for k in ('ctime','sequence','driver_id','driver_name')}
                         if isinstance(event, dict) else None) for event in events]
            return {'shipment_id': sid, 'resolved_shipment_id':resolved, 'success': True, 'events': evidence,
                    'checked_at': datetime.now().astimezone().isoformat()}
        except Exception as error:
            return {'shipment_id': sid, 'success': False, 'error_type': type(error).__name__,
                    'checked_at': datetime.now().astimezone().isoformat()}
        finally:
            client.close()

    pending = [sid for sid in groups if sid not in completed]
    print(json.dumps({'total_rows': len(results)+sum(map(len,groups.values())),
                      'roster_kept':len(results),'candidate_rows':sum(map(len,groups.values())),
                      'unique_shipments':len(groups),'cached':len(completed),'pending':len(pending)}),flush=True)
    with cache.open('a',encoding='utf-8') as out, ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(read,sid):sid for sid in pending}
        failed = 0
        for index,future in enumerate(as_completed(futures),1):
            evidence = future.result()
            completed[evidence['shipment_id']] = evidence
            out.write(json.dumps(evidence,ensure_ascii=False)+'\n');out.flush()
            failed += not evidence['success']
            if index % 50 == 0 or index == len(pending):
                print(json.dumps({'api_done':index,'pending_total':len(pending),'failed':failed}),flush=True)
            if index >= 20 and failed == index:
                # Avoid a full scan against an invalid or expired session.
                for task in futures:
                    task.cancel()
                raise RuntimeError('All initial API reads failed; stopped without mutations')
    for sid,orders in groups.items():
        evidence = completed[sid]
        for order in orders:
            if evidence['success']:
                results.append(classify(order,evidence['events'],roster))
            else:
                results.append({'report_date':str(order['report_date'])[:10], 'order_key':order['order_key'],
                                'order_code':order['order_code'],'stored_rider':order['rider_code'],
                                'decision':'unverified','reason':'api_error','error_type':evidence['error_type']})
    counts = Counter(row['decision'] for row in results)
    by_day = {day: dict(Counter(r['decision'] for r in results if r['report_date']==day))
              for day in sorted({r['report_date'] for r in results})}
    summary = {'cutoff':snapshot['cutoff'],'total':len(results),'counts':dict(counts),'by_day':by_day,
               'unverified_reasons':dict(Counter(r['reason'] for r in results if r['decision']=='unverified')),
               'outside_riders':dict(Counter(r['event_rider'] for r in results if r['decision']=='exclude'))}
    (directory/'plan.json').write_text(json.dumps({'summary':summary,'rows':results},ensure_ascii=False),encoding='utf-8')
    (directory/'summary-before.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({**{k:v for k,v in summary.items() if k!='outside_riders'},
                      'outside_rider_count':len(summary['outside_riders'])}),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('directory',type=Path)
    parser.add_argument('--workers',type=int,default=4)
    parser.add_argument('--interval',type=float,default=.25)
    args=parser.parse_args()
    audit(args.directory,args.workers,args.interval)
