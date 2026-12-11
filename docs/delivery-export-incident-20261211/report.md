# Delivery Backlog export incident, 2026-12-11

Owner approved one canonical SPX export plus ten local Received Time windows via coordinator handoff `msg_759a23467a29`. The collector was promoted at **15:20:43 Vietnam time**, using the existing Delivery OS lock, original module SHA-256 guards, no active Delivery job and expired recorded cooldown. Production config now explicitly selects `canonical_local_windows`. No web Worker deployment, daemon restart, schedule, binding, privilege, Pickup or Delivery Volume change was required.

## Root cause and exact jobs

The screenshot's `171.277 ms` means 171,277 milliseconds elapsed while the job was running; it is not a completed-job latency. The 11.8% figure is the UI's historical failed/completed sample, not an export API error percentage.

- `18678e95-28ee-4e52-9006-673a66d36033`, 14:06:56–14:08:20: failed at a cooldown boundary, already fixed by the preceding work. The local log ends in `SPX create cooldown active; resume after the recorded backoff`.
- `7f7a570b-5403-4b65-b35a-bfa07874806d`, 14:10:30–14:17:24: failed after definitive SPX 90309999 rejections exhausted the existing per-intent budget; ten accepted tasks, six rate rejections across intents.
- `d205f428-59f0-4504-8580-35311250e31f`: succeeded in **713.824s**, twelve accepted tasks, four rate rejections, 3,149 canonical unique records, 3,147 eligible published records.
- `0d6b0f9f-48ff-4cc6-8896-32d644181b7b`: succeeded in **1,075.169s**, twelve accepted tasks, eight rate rejections, 6,616 canonical unique records, 6,614 eligible records. Preparation was **1,066.438s**; publication-boundary-to-finished was **7.070s**. Recorded rejection deadlines total **540s**; task ctime/mtime lifecycles total **216s**. These historical clocks cannot reconstruct exact create/pacing/poll/download/parse/checkpoint timing.
- `71b755ed-770e-4996-91ed-5f0a3fe98eac`, 15:09:32–15:18:30: failed naturally after **537.296s**, two accepted tasks and three rate rejections, without publishing. Its log ends in `SPX create rejection retry budget exhausted; no background retry scheduled`. It was neither stopped nor altered. The prior snapshot remained intact.

The active implementation unnecessarily requested a reference, ten temporal API windows and a final full canonical export. Only the final canonical's rows were published. These twelve creates consumed SPX quota, accumulated pacing/backoff and amplified the chance of exhausting a budget. The ten API observations did not establish a single atomic snapshot and were not the publication source. There was no evidence of same-source queue overlap: the DB intervals after 14:00 show **zero overlapping Delivery Inventory jobs**. Other sources did overlap under the existing concurrency-two daemon; this is not proof that they caused SPX export throttling. The apparent pair of Python worker processes is the venv launcher/child interpreter process chain, not two independent daemons.

## Applied change and safeguards

The new mode creates exactly one exact-scope task using the existing Received Time range, station 4232 and `tracking_status=1`. It validates the successful exact task/full condition, checksummed file, qualified headers, every CSV/XLSX/ZIP physical part and strict record EOF, then produces exactly ten local half-open Received Time windows/checkpoints from that same canonical file. Local windows do not inherit the remote physical-part cap; the canonical physical parts already passed that check. A physical part at or above **10,000** still fails closed. `file_record_limit=0` never means unlimited. Existing 128 MB download/expansion and 500,000-record parser budgets remain.

Frozen plan/config fingerprints reject changing collection mode within an existing job ID. New jobs get independent task/row journals. Resume checks the exact journal task ID, receipt station/window/condition/status, file checksum and physical-part summary; it reparses/revalidates the saved file without another create, poll or download. Lost create responses remain uncertain, and definitive rate rejection budgets remain unchanged. The legacy disabled-config path remains available. Received Time, exact decimal kg, NULL create_time, COT, geography and assigned-rider exclusions are unchanged.

Added bounded local timing/progress JSON and log events for create HTTP, pacing, rejection/backoff, observed export wait, individual poll HTTP/sleep, signed download, file checkpoint, parse, canonical validation, normalized checkpoint read/write, local collection and transformation. Delivery publication logs now measure its existing lease boundary and publish/DB RPC. This does not add a new DB message/authority contract or change the web UI.

## Real post-change E2E

Job **`1e91d0f0-36f9-4425-9629-c3012c8f57a3`**, canonical task **26138903**, was requested at **15:20:46.979849**, started at **15:20:53.535383** and finished SUCCEEDED at **15:22:43.149540** Vietnam time.

- Queue admission: **6.556s**. Worker-start-to-finished: **109.614s**. Request-to-finished: **116.170s**.
- Actual SPX create/task count: **1 / 1**. Rate rejections/backoff: **0 / 0s**. Create HTTP: **0.203s**. Pacing wait: **0s** because this job needed only one create.
- Observed wait-until-success: **96.406s**, containing ten poll HTTP calls totaling **1.251s**, and nine poll sleeps totaling **95.000s**. SPX task ctime/mtime lifecycle: **87s**. Queue and export execution are not separately exposed; polling observations overlap that lifecycle and must not be summed with it.
- Signed URL/download: **0.687s**. Raw-file checkpoint: **0.016s**. Parse: **0.344s**. Canonical normalize/validate: **0.375s**.
- Ten local windows, collect/checkpoint inclusive: **0.875s**, containing checkpoint reads **0.141s** and writes **0.423s**. Inventory transformation: **0.422s**. Total preparation: **99.453s**.
- Publication lease boundary: **0.234s**. Existing compact publish/DB RPC: **8.469s**, including transport/client serialization/DB acknowledgement; internal SQL CPU is not separately observable. The source DB records completion just before the client receives that acknowledgement, so log and DB clocks have a small ordering difference.

The measured worker E2E is 89.8% lower than the immediately preceding successful 1,075.169s run, with 7,642 rather than 6,616 raw canonical records. It is also lower than the earlier 713.824s/3,149-record run. These are real observations at different data volumes and SPX queue conditions, not a controlled constant-workload benchmark or a latency SLA. No synthetic local benchmark is presented as E2E.

## Data reconciliation and UI/D1

The complete canonical CSV contains **7,642 physical/unique records**, one part below cap. Existing business rules exclude one assigned rider and one unresolved geography record. **7,640/7,640** Supabase rows were read with pagination: missing **0**, extra **0**, duplicate **0**, field mismatch **0**. Independent raw-CSV checks pass for numeric kg, Received Time/UTC+7, report date, COT, rider exclusion and normalized geography/status/type. Every published record has non-NULL kg and NULL create_time. Canonical versus ten local windows has zero ID/content skew.

See `production-reconciliation.json` for the full result. At **15:25:47** the existing automatic cron's D1 mirror matched the new snapshot: **7,640 rows / 7,640 unique**, missing/extra/field mismatches **0**. The actual reader model produced **7,640 rows**, used every Input Weight value correctly, and retained exact kg strings through D1. Its SHA-256 `085631d0785ce3e36df736d65a3a5428492c858cd4734027a3de5421b6ef951a` matches the previous deployed isolated web artifact's model. `d1-reconciliation.json` records the result. The mirror was still old at the **15:24:40** observation and new by **15:25:47**; this is an observation bracket, not an exact cron execution-duration measurement. First verified D1 availability was approximately **184.3s after source completion** and **300.5s after the original request**. No D1 manual write or forced sync was performed.

The existing Data Sources UI polls every 5 seconds while jobs are active. The Delivery inventory page polls its head every 8 seconds when awaiting a snapshot and every 60 seconds otherwise, and skips hidden-tab polling. Its reader fetches the current Supabase head first and falls back to Supabase whenever D1 does not contain that exact snapshot, so D1 cron lag is not a mandatory delay before serving the new snapshot. The 60-second cache is keyed by snapshot ID. Actual browser paint and user-tab poll phase were not instrumented; configured intervals are not claimed as measured browser latency.

A private copy of this real job's raw file and ten durable checkpoints was resumed with all network sends forbidden: **7,640 identical records**, ten resumed windows, zero fetch callbacks and **zero network calls**. The **0.438s** observed there is local resume only, explicitly not E2E.

## Validation, artifact and rollback

**124 Python tests pass** against both the isolated candidate and promoted modules, including Delivery export/inventory, strict multipart/cap/EOF and field failures, COT/decimal/null semantics, cached-receipt/file tampering, lost-create intent, rate budget, source control/worker/retry and Pickup regression coverage. The Node RPC-to-D1-to-reader weight/null roundtrip test also passes. Mode changes on the same job are rejected before creating a client. Production code was promoted from only five explicitly hashed collector modules; test edits are limited to the new incident tests and the existing Received Source fixture/mode-isolation assertions. Unrelated dirty edits were preserved; no dirty-tree web deployment or PR was made.

An enqueue succeeded once but its local response receipt initially hit a Windows cp1252 encoding error. The exact newly created DB job was recovered by read-only query; the RPC was not retried. The script now uses UTF-8 plus atomic receipt replacement. This local evidence-writing error did not affect the export or publication.

Evidence files include `promotion.json`, `baseline-hashes.json`, `run-intent.json`, `job-timing-evidence.json`, `production-reconciliation.json`, `d1-reconciliation.json`, `offline-resume.json` and `processes-after.json`. Raw CSV, normalized shipment IDs and complete DB readback stay in private LocalAppData paths, outside the public evidence archive. No credential or signed URL was emitted.

To roll back only the mode for a future job, wait until Delivery is idle and set `collection_mode` back to `api_windows`; use a new job ID, never change a frozen plan. To return to the legacy reader set `enabled=false` before a future job. Both preserve the nullable kg column and existing reader compatibility. Original module/config backups and hashes are in `before/` and `baseline-hashes.json`; the new metrics module did not previously exist. Do not overwrite a later module change without checking hashes. No production mutation beyond the approved collector mode/code and the single test job is required.
