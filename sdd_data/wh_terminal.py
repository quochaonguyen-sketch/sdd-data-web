"""Recheck open WH shipments until SPX confirms a terminal event."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import logging

from .clients import AuthenticationError
from .config import ROOT, Settings
from .runner import RunLock, configure_logging
from .source_control import Control
from .transform import TZ, as_datetime
from .wh_tracking import WhClient, SOC_RETURNED_CODES

TERMINAL = {'4': 'Delivered', **{code: 'return_SOC_Returned' for code in SOC_RETURNED_CODES}}


def terminal_event(events, tracking_since):
    pending = list(events)
    latest = None
    while pending:
        event = pending.pop()
        if not isinstance(event, dict):
            continue
        for key in ('children', 'event_children'):
            if isinstance(event.get(key), list):
                pending.extend(event[key])
        status = str(event.get('status'))
        # SPX can append this routing audit event immediately after delivery.
        if status == '648' and event.get('message') == 'Auto reroute SDD order':
            continue
        stamp = as_datetime(event.get('timestamp'))
        if stamp and (latest is None or stamp > latest[0]):
            latest = stamp, status
    if latest and latest[0] <= datetime.now(TZ) + timedelta(minutes=1):
        if tracking_since and latest[0] < tracking_since:
            return {}
        state = TERMINAL.get(latest[1])
        if state:
            return {'terminal_status': state, 'terminal_at': latest[0].isoformat()}
    return {}


def reconcile_wh_terminal(settings, control, *, backfill=False):
    if settings.station_id != '4232' or settings.wh_archive_enabled is True:
        raise RuntimeError('WH terminal reconciliation requires primary snapshots for station 4232.')
    client = WhClient(settings)
    try:
        query = {'p_limit': 24}
        if backfill:
            query = {'p_limit': 100, 'p_checked_before': datetime.now(TZ).isoformat()}

        def check(candidate):
            shipment = candidate['shipment_id']
            try:
                events = client.tracking_events(shipment)
            except AuthenticationError:
                raise
            except RuntimeError:
                return None
            tracking_since = candidate.get('tracking_since', candidate.get('received_at'))
            since = datetime.fromisoformat(tracking_since) if tracking_since else None
            return {'shipment_id': shipment, **terminal_event(events, since)}

        with ThreadPoolExecutor(max_workers=min(3, settings.workers)) as pool:
            while candidates := control.rpc('read_wh_terminal_candidates', **query):
                checks = [result for result in pool.map(check, candidates) if result is not None]
                changed = control.rpc('record_wh_terminal_checks', p_checks=checks) if checks else 0
                delivered = sum(row.get('terminal_status') == 'Delivered' for row in checks)
                returned = sum(row.get('terminal_status') == 'return_SOC_Returned' for row in checks)
                logging.info('WH terminal reconciliation: checked=%s delivered=%s returned=%s pending=%s errors=%s snapshots=%s',
                             len(checks), delivered, returned, len(checks) - delivered - returned,
                             len(candidates) - len(checks), changed)
                if backfill and len(checks) != len(candidates):
                    raise RuntimeError('WH: incomplete backfill; failed requests are still due.')
                if not backfill:
                    break
            else:
                logging.info('WH terminal reconciliation: no due orders.')
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--backfill', action='store_true')
    args = parser.parse_args()
    configure_logging()
    settings = Settings.load()
    control = Control(settings)
    try:
        with RunLock(ROOT / 'data' / 'wh-terminal-reconciliation.lock'):
            reconcile_wh_terminal(settings, control, backfill=args.backfill)
    finally:
        control.close()


if __name__ == '__main__':
    main()
