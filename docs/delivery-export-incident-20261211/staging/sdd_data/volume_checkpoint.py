"""Durable pickup-volume reads and idempotent publication, scoped to station/day."""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import tempfile
import zlib

log = logging.getLogger(__name__)


def directory(client, day):
    scope = [str(client.settings.station_id), str(client.api_url), day, 1]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:20]
    path = Path(client.checkpoint_root) / f"pickup-{day}-{key}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def atomic_json(path, body):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, pending = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(body, out, ensure_ascii=False, separators=(",", ":"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(pending, path)
    finally:
        Path(pending).unlink(missing_ok=True)


def fetch_resumable(client, day, start, finish):
    from .clients import split_window, volume_fields
    from .retry import SourceBusy

    path = directory(client, day) / "fetch.sqlite3"
    db = sqlite3.connect(path)
    try:
        db.execute("pragma synchronous=FULL")
        db.execute("create table if not exists windows (start integer primary key, finish integer not null, payload blob)")
        expected = start
        for left, right in db.execute("select start,finish from windows order by start"):
            if left != expected or right < left or right > finish:
                log.warning("Pickup checkpoint has invalid time coverage; re-reading complete source.")
                with db:
                    db.execute("delete from windows")
                break
            expected = right + 1
        last = db.execute("select max(finish) from windows").fetchone()[0]
        cursor = start if last is None else last + 1
        # Extend today's checkpoint as new time ranges become available.
        with db:
            while cursor <= finish:
                right = min(cursor + 3599, finish)
                db.execute("insert into windows values (?,?,null)", (cursor, right))
                cursor = right + 1
        counts = db.execute("select count(*),count(payload) from windows").fetchone()
        log.info("Pickup checkpoint %s: %s/%s lo da luu; tiep tuc phan con thieu.", day, counts[1], counts[0])
        queue = deque(db.execute("select start,finish from windows where payload is null order by start"))
        first_error = None
        completed = counts[1]
        workers = max(1, min(4, client.settings.workers))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = {}
            while queue or pending:
                while queue and len(pending) < workers and first_error is None:
                    left, right = queue.popleft()
                    pending[pool.submit(client.read_window, "pickup", left, right)] = (left, right)
                if not pending:
                    break
                ready, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in ready:
                    left, right = pending.pop(future)
                    try:
                        data = future.result()
                        total, rows = int(data["total"]), data["list"]
                        if total < 0 or not isinstance(rows, list):
                            raise RuntimeError("Invalid SPX volume response; checkpoint retained.")
                        if total > len(rows) and left < right:
                            children = split_window(left, right, total)
                            with db:
                                db.execute("delete from windows where start=?", (left,))
                                db.executemany("insert into windows values (?,?,null)", children)
                            queue.extend(children)
                            continue
                        if total > len(rows):
                            rows = client.fetch_window("pickup", left, right)
                        identities = [str(row.get("shipment_id") or "") for row in rows]
                        if len(rows) != total or any(not key for key in identities) or len(set(identities)) != total:
                            raise RuntimeError("SPX volume count/identities do not match; checkpoint retained.")
                        payload = zlib.compress(json.dumps([volume_fields(row) for row in rows], ensure_ascii=False).encode("utf-8"))
                        with db:
                            db.execute("update windows set payload=? where start=?", (payload, left))
                        completed += 1
                        total_windows = db.execute("select count(*) from windows").fetchone()[0]
                        log.info("Pickup %s: da luu lo %s-%s (%s don), hoan tat %s/%s lo.", day, left, right, total, completed, total_windows)
                    except Exception as error:
                        # Drain in-flight successful batches before surfacing the error.
                        first_error = first_error or error
        if first_error is not None:
            raise first_error
        rows, seen = [], set()
        for left, right, payload in db.execute("select start,finish,payload from windows order by start"):
            if payload is None:
                raise RuntimeError("Incomplete pickup checkpoint; publication refused.")
            try:
                batch = json.loads(zlib.decompress(payload))
                if not isinstance(batch, list) or any(not isinstance(row, dict) for row in batch):
                    raise ValueError("Invalid checkpoint batch")
            except (ValueError, zlib.error):
                with db:
                    db.execute("update windows set payload=null where start=?", (left,))
                raise SourceBusy("Pickup checkpoint batch damaged; batch will be fetched again.") from None
            for row in batch:
                identity = str(row.get("shipment_id") or "")
                if not identity or identity in seen:
                    # SPX moved identities across windows; re-read rather than silently double-count.
                    with db:
                        db.execute("update windows set payload=null")
                    raise SourceBusy("SPX pickup identities changed across windows; re-read required.")
                seen.add(identity)
            rows.extend(batch)
        return rows
    finally:
        db.close()


def publish_resumable(store, day, rows):
    from .transform import JOBS

    path = publication_path(store, day)
    canonical = sorted(rows, key=lambda row: row["summary_id"])
    digest = hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if state.get("digest") != digest:
        state = {"digest": digest, "written": 0, "deleted": 0,
                 "stale": sorted(store.existing_ids(JOBS["pickup"], day) - {r["summary_id"] for r in rows})}
        atomic_json(path, state)
    size = max(1, min(200, store.settings.batch_size))
    while state["written"] < len(canonical):
        index = state["written"]
        batch = canonical[index:index + size]
        store.request("POST", JOBS["pickup"], {"on_conflict": "summary_id"}, batch)
        # An uncertain HTTP acknowledgement may replay this batch; upsert never adds counts.
        state["written"] += len(batch)
        atomic_json(path, state)
        log.info("Pickup %s: da ghi %s/%s dong tong hop; tien do da luu.", day, state["written"], len(canonical))
    stale = state["stale"]
    while state["deleted"] < len(stale):
        batch = stale[state["deleted"]:state["deleted"] + 30]
        store.request("DELETE", JOBS["pickup"], {**store.scope(day, "pickup"),
            "summary_id": "in.(" + ",".join(json.dumps(key, ensure_ascii=False) for key in batch) + ")"})
        state["deleted"] += len(batch)
        atomic_json(path, state)
    return {"upserted": len(canonical), "stale_removed": len(stale)}


def publication_path(store, day):
    scope = [str(store.settings.supabase_url), str(store.settings.station_id), list(store.settings.areas), day]
    key = hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:20]
    return Path(store.checkpoint_root) / f"publish-pickup-{day}-{key}.json"


def clear_completed(client, store, day):
    # Only clear after both the volume summary and shop-volume publication succeeded.
    (directory(client, day) / "fetch.sqlite3").unlink(missing_ok=True)
    publication_path(store, day).unlink(missing_ok=True)
