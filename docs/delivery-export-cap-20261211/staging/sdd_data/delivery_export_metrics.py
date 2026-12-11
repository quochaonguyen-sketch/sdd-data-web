"""Delivery-only bounded timing/progress; never accepts source rows or credentials."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time


class ExportMetrics:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.started = time.monotonic()
        self.totals = {}
        self.counts = {}
        self.events = 0
        self.attempt = datetime.now(timezone.utc).isoformat()

    def record(self, phase, seconds=0, **values):
        # Call sites supply only task/window/count/state/timing metadata.
        seconds = max(0, seconds)
        self.totals[phase] = self.totals.get(phase, 0) + seconds
        self.counts[phase] = self.counts.get(phase, 0) + 1
        entry = dict(at=datetime.now(timezone.utc).isoformat(), attempt=self.attempt,
                     phase=phase, seconds=round(seconds, 6), **values)
        if self.events < 5000:
            with (self.folder / 'timing.jsonl').open('a', encoding='utf-8') as handle:
                handle.write(json.dumps(entry, separators=(',', ':')) + '\n')
            self.events += 1
        pending = self.folder / 'progress.pending'
        pending.write_text(json.dumps({**entry, **self.summary()}), encoding='utf-8')
        pending.replace(self.folder / 'progress.json')
        logging.getLogger(__name__).info('Delivery export %s: %.3fs %s', phase, seconds, values)

    @contextmanager
    def span(self, phase, **values):
        began = time.monotonic()
        self.record(phase + '_started', **values)
        try:
            yield
        except BaseException:
            self.record(phase, time.monotonic() - began, outcome='failed', **values)
            raise
        else:
            self.record(phase, time.monotonic() - began, outcome='succeeded', **values)

    def summary(self):
        return {'attempt': self.attempt, 'elapsed_seconds': round(time.monotonic() - self.started, 6),
                'seconds': {k: round(v, 6) for k, v in self.totals.items()}, 'counts': dict(self.counts),
                'timing_note': 'Nested spans overlap; server lifecycle is queue plus execution, not separately observable.'}


class TimedCheckpoint:
    def __init__(self, checkpoint, metrics):
        self.checkpoint, self.metrics = checkpoint, metrics

    def get(self, window):
        with self.metrics.span('checkpoint_read'):
            return self.checkpoint.get(window)

    def put(self, window, result):
        with self.metrics.span('checkpoint_write'):
            return self.checkpoint.put(window, result)

    def close(self):
        self.checkpoint.close()
