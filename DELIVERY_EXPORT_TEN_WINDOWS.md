> 2026-12-11: Historical order-create-time candidate record. Production Delivery Backlog now uses Received Time / Input Weight(Kg), with ten API windows and one canonical publication. See [current production report](docs/delivery-export-20261211/report.md); the old qualification gates below are superseded for the active reader.

# Delivery Backlog export: ten sequential initial windows, OFF pending qualification

Updated 2026-12-10 on the local machine. The owner authorized official operation after qualification. That authorization is retained; the remaining blocker is missing source evidence, not another deploy-permission request. No production export task, activation, schedule, daemon restart, Google access or web artifact change occurred in this task. Delivery Volume history, Pickup and OFF remain untouched.

## Implemented behavior

`collect_delivery_exports` now defaults to ten consecutive half-open **order create_time** intervals, processed serially. These are time partitions, not concurrent requests or a guarantee of 2,000 orders per file. A shorter range produces `min(10, duration_in_seconds)` valid intervals; no zero-width interval is created. Empty order intervals require an independent zero count and a valid header/schema.

Any CSV reaching 10,000 data records, explicit truncation or a larger independent count causes subdivision of that interval. A single second still reaching the cap fails closed. The default whole-collection budget remains 128 visited windows and 500,000 unique records. Accepted leaves must be below cap and match their independent unique count; the union is deduplicated by shipment, with conflicting versions rejected.

`delivery_export_checkpoint.py` stores each validated result, including capped parents, in private SQLite WAL/FULL checkpoints before proceeding. Resume revalidates the saved results and rebuilds the plan/union without recreating completed tasks. A publication is bound to account/session scope, hub/status, frozen range, initial partition count, CSV schema, boundary evidence and qualification fingerprints. Changed plans, corrupt checksums, forbidden/non-normalized fields, changed completed results and a 128 MB per-publication checkpoint budget fail closed. Normalized business records stay in the worker's private `data/delivery-export` path; no signed URL or auth value is saved.

`delivery_export_source.py` supplies explicit reader selection through `DeliveryExportOptions`, default `enabled=False`. `prepare_inventory(..., export_options=None)` retains the current `InventoryClient` path. No environment flag, activation marker or source-job caller was changed. Explicit export selection requires a qualified adapter and create-request/full-condition/CSV/natural-reconciliation fingerprints, matching account scope, status `1`, current station and verified inclusive/exclusive bounds plus `Asia/Ho_Chi_Minh` timezone. The frozen range must preserve the existing lookback duration and `now-2` inclusive upper cutoff.

The adapter must associate every CSV with the exact task, full condition, station and report, and only accept succeeded tasks. The existing parser and `build_inventory` keep buyer geography, station-received report day, WH/MP COT and assigned-driver exclusion. Whole-window counts are checked again at the end and `reconcile_union` must confirm the complete current source union. A count-preserving replacement of shipment IDs therefore cannot silently pass. Failure never falls back to a different reader after export was explicitly selected. There is still no guessed live create implementation.

## Checks and read-only source availability

The selected regression set comprises the export tests, ten-window/resume/selection tests, existing Delivery Inventory, auth and cross-runtime credential transport tests. The final run uses `NODE_EXECUTABLE` so the cross-runtime test is executed rather than skipped. Tests exercise uneven ranges, ranges shorter than ten seconds, empty order intervals and their resume, skewed distributions requiring more than ten tasks, exact-cap single-second failure, interrupted collection, capped-parent reuse, checkpoint corruption/budget/isolation, boundary/timezone gates, default-OFF selection, unchanged legacy transformation, changed natural source data and cancellation.

A bounded read-only recheck using the existing worker session returned HTTP 200 / `retcode=0`, `total=0` for both a recent list of at most 20 tasks and exact `task_ids=26110036`, count 1. Auth refresh and browser login were explicitly disabled for this probe. No task was created, no CSV was downloaded and no auth or signed URL was emitted. Evidence: `C:/Users/SPXVN19681/AppData/Local/Temp/sdd-spx-ten-windows-task1caec-20261210/availability.json`.

Official operation still needs the actual create-export method/path/body and response task ID with secrets removed, the full task condition, a completed CSV task available to the worker account, real schema/status/station validation, create-time inclusivity/timezone proof and a natural complete-source reconciliation. The earlier frontend create endpoint candidate alone is insufficient. Once those gates pass, activation is already authorized; until then the live source stays on tracking search.

## Synthetic 20,000-order benchmark

Three warmups followed by 15 interleaved monotonic-timer rounds per case, UTF-8 BOM/CRLF CSV with 12 columns. The narrow fixture averages about 143 bytes/data record; the wide Unicode fixture about 555, including quoted embedded newlines. These are synthetic records, not a qualified real SPX CSV schema.

- **Ten initial intervals, narrow:** 10 simulated tasks / 10 accepted leaves, 20,000 records parsed, 2,860,460 CSV bytes. Fresh local median **1.535 s**, range **0.918–1.629 s**. Resume local median **0.278 s**, range **0.141–0.303 s**, zero new fetch/task callbacks.
- **Ten initial intervals, wide Unicode:** 10 simulated tasks / 10 leaves, 20,000 records, 11,100,460 CSV bytes. Fresh median **2.548 s**, range **1.679–2.677 s**. Resume median **0.445 s**, range **0.109–0.464 s**, zero new task callbacks.
- **Paired baseline with one initial interval and the same new durable checkpoints:** root 20,000 records hits cap, both 10,000-record children must also split, yielding 7 simulated tasks / 4 accepted leaves. It parses 50,000 CSV records / 7,147,442 bytes including discarded capped parents. Fresh median **3.520 s**, range **2.664–3.715 s**; resume median **0.670 s**, range **0.402–1.060 s**.

The earlier benchmark's 0.569 s preplanned / 1.362 s adaptive narrow medians did not persist full normalized result rows. They must not be interpreted as a direct before/after speed comparison with this more complete checkpoint path. The new paired baseline measures the same checkpoint behavior, fixture width and current machine load as the ten-window case.

Timing includes parsing/validation, planner/merge/dedup, actual SQLite task-intent commits and normalized-window commits, closing/reopening and resume. Fixture generation and input disk reads are excluded; CSV bytes are already in RAM. Network roundtrips are **zero**. SPX creation, queue/export/polling, signed URL/download, independent source count/reconciliation HTTP, geography/COT transformation and Supabase publication are excluded. The 180-second polling budget is a configured ceiling, not observed SPX latency.

For serial operation, total wall time is the sum of each task's create HTTP, observed wait-until-ready (including queue/export/poll), signed-URL/download time, plus source reconciliation, local processing and publication. Those remote terms remain unmeasured; no end-to-end duration is claimed. Ten time partitions may require more than ten tasks when distribution is skewed, and never prove two files are sufficient.

Detailed timing samples, before/after source hashes and scripts are in `C:/Users/SPXVN19681/AppData/Local/Temp/sdd-spx-ten-windows-task1caec-20261210/benchmark-results.json` and its containing folder. Source hashes were unchanged during the benchmark. The benchmark removes only its own temporary SQLite files after timing, retaining the small JSON evidence.
