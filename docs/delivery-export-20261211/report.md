# Delivery Backlog: SPX pure export đã chạy chính thức

Đã chuyển nguồn `delivery_inventory → prepare_inventory → publish_sdd_delivery_inventory → lmhub_inventory_rows` sang SPX export, station **4232**, theo quyết định dùng **Received Time + Input Weight(Kg)**. Job **d205f428-59f0-4504-8580-35311250e31f** SUCCEEDED lúc **2026-12-11T14:30:42.699836+07:00**. Không đổi Delivery Volume lịch sử, Pickup, quyền/authority, binding, secret, lịch hoặc daemon.

Production: https://sdd-performance-project.sdd-ops-quochao.workers.dev/inventory-delivery ; endpoint hiện hành `/api/inventory-delivery`. Reader release **52daa5ad-6f16-432d-a520-81a0c89517a7**, 100%, build `FN5_P0wMGAzH89nxNc6Rb`. Bản reader ưu tiên kg từ file; dữ liệu legacy thiếu Input Weight tiếp tục dùng measurement cũ. Hai API Delivery/Pickup anonymous đều 401.

## Lượt chạy thật và đối chiếu

- Canonical task **26137042**: **3149 dòng / 3149 ID duy nhất**, UTF-8 CSV, 53 cột, một part, chưa chạm 10.000. Export tạo 2026-12-11T14:29:48+07:00, hoàn tất 2026-12-11T14:30:24+07:00.
- Filter thực: `received_time` từ **2026-11-27T14:18:50+07:00** đến **2026-12-11T14:18:48+07:00** bao gồm hai đầu, `tracking_status=1` (LMHub_Received), `current_station_ids=[4232]`. Không dùng task ctime/mtime làm thời gian đơn.
- Ghi **3147 dòng / 3147 ID** vào primary **pfqqxaflhefprilkotlu.supabase.co / public.lmhub_inventory_rows**, snapshot ID bằng job ID. Loại **1** đơn có rider và **1** đơn chưa rõ địa bàn theo builder/cached Coverage + alias hiện hành; zone chưa rõ là `XÃ TÂN HÙNG-01`. Không gán khu vực phỏng đoán.
- Đọc đủ pagination từ DB: thiếu **0**, dư **0**, mismatch **0**. Đối chiếu độc lập raw CSV → kg NUMERIC, Received Time/UTC+7, report_date, COT, địa bàn, trạng thái: toàn bộ đúng. **3147** kg hợp lệ, **3147 create_time NULL**; không bịa thời gian tạo đơn. Ngày dữ liệu đã ghi: **2026-11-28…2026-12-11**.
- Mirror `BACKLOG_HISTORY / sdd-backlog-history / delivery_backlog_live_chunks` tự cập nhật bởi cron hiện có `*/5 * * * *`: **3147 dòng / 3147 ID**, thiếu/dư/mismatch đều 0. D1 giữ kg dạng chuỗi thập phân chính xác; model UI đọc đủ **3147** dòng và dùng đúng kg. Không sửa lịch hoặc ghi D1 thủ công.

Đã chạy **10 cửa sổ API tuần tự**, checkpoint từng lượt; tổng union quan sát **3062**. Canonical sau đó có **87** ID mới, **0** ID mất, **0** ID chung đổi nội dung. Theo chỉ đạo coordinator, công bố duy nhất canonical, không trộn union ở nhiều thời điểm. Lượt thành công dùng 12 task: reference + 10 cửa sổ + canonical; danh sách đầy đủ trong `production-status.json`.

Hai lần thử trước dừng trước publish: một lỗi sát ranh cooldown đã sửa bằng chờ phần thời gian còn lại; một lần hết budget SPX 90309999. Lượt thành công có 4 lần rate rejection, tối thiểu 30 giây giữa tạo task, backoff có giới hạn và không retry request tạo task mất phản hồi. Thời gian chuẩn bị thật **706.641s**; toàn job **713.824s** (~11.90 phút) cho 3149 đơn CSV, **không phải benchmark E2E 20.000 đơn**.

## Contract, SQL và checks

API thực lấy từ frontend AM_HUB và task thật: `POST /api/admin/tracking/am_hub/forward/export` với `tracking_status`, `received_time`, `current_station_ids`; poll `list_for_portal?count=1&task_ids=<exact ID>`, status 2; signed download `source=fms` và cùng exact task. Tải signed file bằng session anonymous tách khỏi cookie SPX; signed URL không lưu/log. Đã xác minh canary Received Time một giây task **26135375**, request hai đầu bằng nhau trả đúng 1/1 ID, UTC+7. Các download host được xác minh có bs/ws/sp; không mở wildcard.

Migration additive đã áp dụng: `weight-primary-review.sql`, SHA256 `0fca9a1d5aa7250624471e97ae40230b7ceace01ba77ded3b0a8f0ed02052318`: `input_weight_kg numeric NULL`, check 0…1.000.000; publisher6 giữ nguyên lease/ownership, compact tương thích cả 4/5 fields, live RPC trả kg text. Ba routine có hash guard và baseline/rollback. ACL nguyên trạng, RLS bật, publisher chỉ service_role. Không cài migration candidates khác. Kiểm DB trên TEMP clone publisher6/7 → compact → reader trong transaction rollback: decimal **0.123456789123456789**, NULL create_time, legacy4/new5 và chặn weight âm đều đạt; không có synthetic data gửi sang Source2.

**135 Python tests** (gồm regression Pickup), **5 Node tests** (RPC → D1 JSON → reader và legacy behavior), TypeScript/OpenNext isolated build và production-provenance **585 files** đều pass. Build cô lập chỉ đổi model/Delivery API cần thiết, giữ các dependency production đang dùng; không deploy nguyên dirty tree. Release cuối giữ **174** parent asset hashes, collision 0 và mọi binding/plain-text value/secret name. Các runtime warning dependency đã có không làm fail build.

## Benchmark và giới hạn thật

20.000 unique synthetic rows, 53 cột, **11,187,750 bytes** (~559.39 bytes/record), monotonic `perf_counter_ns`, 7 lượt đo sau warmup: parse/validate Received Time/kg + merge/dedup + SQLite WAL FULL checkpoint **median 0.617s**, range 0.613–0.625s; 10 synthetic task calls. Skew chạm cap cần **14 calls**, đọc 40,000 physical rows kể cả parent bị cắt, median **1.299s**, range 1.278–1.559s. Resume median 0.063s, không tạo task mới. Fixture generation, SPX queue/export/download, pacing/backoff, publish và UI/D1 bị loại khỏi timing này; không suy ra tổng thời gian 20.000 từ số local.

Không có independent server order count hoặc API as-of đã được xác minh; task thành công, exact filter, đủ bytes/strict CSV EOF, đủ parts và dưới mức 10.000 do owner cung cấp là bằng chứng hiện dùng. **Không suy unlimited từ file_record_limit=0. Canonical có part chạm/qua 10.000 sẽ fail closed**, cần manifest/count contract hoặc quyết định cụ thể cho temporal-skew publication; vì vậy chưa cam kết production E2E 20.000. Các part chạm cap khi thu thập vẫn chia nhỏ tiếp, một giây chạm cap dừng. ZIP/XLSX đọc đủ parts với budget; serial date Excel chưa có mẫu Delivery xác minh sẽ không đoán timestamp. Budget download/expanded 128MB, 500.000 records, tối đa 128 task attempts cho planner. Parser giữ Unicode và số kg decimal, bỏ phone/address/product fields khỏi normalized checkpoint. Không gọi tracking/bulky/address/product hoặc Google enrichment trong pure export; dùng Coverage cache + alias sẵn có, timestamp cache có trong stats.

## Vận hành, rollback và evidence

Active config: `C:/code/sdd-web-data/data/delivery-received-export.json`, default mode hiện hành `api_windows`, 10 initial windows. Shared source_job chỉ thêm publication_job_id cho nhánh Delivery. Từng job có frozen plan, exact task journal, normalized checksummed checkpoint; recover lost create chỉ nhận một task khớp đầy đủ filter/station và intent time, không chọn latest bất kỳ. Candidate một canonical file chia 10 local windows có test nhưng **chưa bật**, không thay chính sách 10 task API production.

Rollback collector bằng đặt config `enabled=false` trước job mới: reader quay về nhánh legacy mặc định; không cần restart daemon hoặc đổi lịch. Giữ cột nullable để không mất kg; chỉ dùng SQL rollback guarded nếu cần và sau khi đã dừng nhánh export. Bản reader vẫn tương thích legacy NULL weight. Các web versions trước (31ed5f70 và fb180a1a) vẫn có trên Cloudflare. Không rollback bằng force qua hash mismatch.

Evidence chính: `production-reconciliation.json`, `d1-reconciliation.json`, `production-status.json`, `web-deployment.json`, `weight-apply-evidence.json`, `acl-postcheck.json`, `canonical-qualification.json`, `benchmark-received-20000.json`. Raw CSV/normalized IDs/cookie nằm ngoài evidence package trong thư mục private; package không chứa cookie/token/signed URL. Các file SQL có comment REVIEW ONLY từ thời điểm tạo được giữ nguyên bytes để bảo toàn SHA của lần apply; trạng thái đã apply nằm trong evidence và report này.

## Archive

Source/evidence archive: `C:\code\sdd-web-data\docs\delivery-export-20261211\delivery-received-source-evidence.zip`. Isolated built Worker archive: `C:\code\sdd-web-data\docs\delivery-export-20261211\delivery-received-worker-52daa5ad.zip`. Checksums và danh sách whitelist: `package-checksums.json`. Không chạy lại script apply SQL/release một cách tự động: các guard deliberately từ chối baseline đã đổi.
