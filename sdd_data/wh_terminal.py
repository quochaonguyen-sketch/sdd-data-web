"""Recheck stored WH receipts until SPX confirms a terminal event."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import logging

from .clients import AuthenticationError
from .config import ROOT, Settings
from .runner import RunLock, configure_logging
from .source_control import Control
from .transform import TZ, as_datetime
from .wh_tracking import WhClient

TERMINAL = {'4': 'Delivered', '6': 'return_SOC_Returned'}


def terminal_event(events, received_at):
    pending = list(events)
    latest = None
    while pending:
        event = pending.pop()
        if not isinstance(event, dict):
            continue
        for key in ('children', 'event_children'):
            if isinstance(event.get(key), list):
                pending.extend(event[key])
        stamp = as_datetime(event.get('timestamp'))
        if stamp and (latest is None or stamp > latest[0]):
            latest = stamp, str(event.get('status'))
    if latest and received_at <= latest[0] <= datetime.now(TZ) + timedelta(minutes=1):
        state = TERMINAL.get(latest[1])
        if state:
            return {'terminal_status': state, 'terminal_at': latest[0].isoformat()}
    return {}


def reconcile_wh_terminal(settings, control, *, backfill=False):
    if settings.station_id != '4232' or settings.wh_archive_enabled is True:
        raise RuntimeError('WH terminal reconciliation requires primary snapshots for station 4232.')
    client = WhClient(settings)
    try:
        def check(candidate):
            shipment = candidate['shipment_id']
            try:
                events = client.tracking_events(shipment)
            except AuthenticationError:
                raise
            except RuntimeError:
                return None
            received = datetime.fromisoformat(candidate['received_at'])
            return {'shipment_id': shipment, **terminal_event(events, received)}

        with ThreadPoolExecutor(max_workers=min(3, settings.workers)) as pool:
            while candidates := control.rpc('read_wh_terminal_candidates', p_limit=24):
                checks = [result for result in pool.map(check, candidates) if result is not None]
                changed = control.rpc('record_wh_terminal_checks', p_checks=checks) if checks else 0
                delivered = sum(row.get('terminal_status') == 'Delivered' for row in checks)
                returned = sum(row.get('terminal_status') == 'return_SOC_Returned' for row in checks)
                logging.info('WH terminal reconciliation: checked=%s delivered=%s returned=%s pending=%s errors=%s snapshots=%s',
                             len(checks), delivered, returned, len(checks) - delivered - returned,
                             len(candidates) - len(checks), changed)
                if not backfill or len(checks) != len(candidates):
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
