# Tác vụ snapshot SDD

Chạy các tác vụ trên một máy Windows vận hành worker có Python trong `.venv`, phiên SPX còn hiệu lực, Node.js và quyền ghi Cloudflare D1. Các tác vụ dùng phiên SPX của worker và tài khoản Wrangler trên máy. Cài Node.js từ phiên bản 22 trở lên.

```powershell
npm.cmd ci --prefix snapshot_jobs
powershell.exe -NoProfile -ExecutionPolicy Bypass -File snapshot_jobs/register.ps1
```

| Giờ Việt Nam | Tác vụ |
| --- | --- |
| 00:15 | Báo cáo mã đơn Pickup của ngày trước. File local ở `data/pickup-daily/` và bản lưu web ở Cloudflare D1 `sdd-pickup-daily`. |
| 13:00 và 17:00 | Pickup On Hold COT1 và COT2. File local ở `data/pickup-onhold/`. Outbox chuyển các bản đã chốt sang D1 `sdd-backlog-history`. |
| 17:45 | Cân nặng Delivery từ hai bản chốt 13:30 và 17:30, lưu ở D1 `sdd-backlog-history`. |
| Mỗi 10 phút, 06:00–22:59 | Bổ sung cân nặng đơn tồn Delivery hiện tại từ API danh sách SPX. |
| 06:00 | Đồng bộ tab LOST và bổ sung kết quả tra SPX. |
| 00:15 | Sao lưu On-Hold và lịch sử vận hành vào Supabase lưu trữ. |
| Mỗi 5 phút | Đối soát trạng thái cuối của các đơn WH chưa kết thúc. |

Chạy `register.ps1` dưới tài khoản Windows vận hành tác vụ. Lịch dùng phiên Windows đang đăng nhập. Chỉ đăng ký trên một máy để tránh hai máy cùng tạo bản chốt. Repo chứa mã và lịch. Cookie, file báo cáo và cấu hình đăng nhập nằm ngoài Git.

Có thể dùng `register.ps1 -RegisterDataSyncOnly` để đăng ký riêng LOST, On-Hold Archive và WH. Nếu tác vụ đã tồn tại, lệnh giữ lịch, tài khoản và thiết lập hiện tại rồi chuyển lệnh chạy về SDD Web Data. LOST và On-Hold Archive dùng chung các hàm xử lý và cấu hình của website qua `WEBSITE_DIR`.

`node snapshot_jobs/sync-lost.cjs --check` và `node snapshot_jobs/sync-onhold-archive.mts --check` kiểm tra kết nối và dữ liệu mà không ghi.
