"""Sync today's SPX tickets and older tickets that RiderHub still shows as open."""
import json
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import requests

from sdd_data.clients import SpxClient
from sdd_data.config import Settings
from sdd_data.retry import RETRYABLE_HTTP, wait_before_retry


VIETNAM = timezone(timedelta(hours=7))
SPX_API = "https://spx.shopee.vn/api/support_center/admin/ticket/"
PAGE_SIZE = 100
OPEN_STATUSES = [status for status in range(1, 17) if status != 8]


def ticket_id(value):
    key = str(value or "").upper()
    if not re.fullmatch(r"TLIV[A-Z0-9]{1,80}", key):
        raise ValueError("SPX trả mã ticket không hợp lệ.")
    return key


def number(value):
    return int(value) if str(value).isdigit() and int(value) > 0 else 0


def text(value, limit):
    return (value.strip()[:limit] or None) if isinstance(value, str) else None


def timestamp(value, zone=timezone.utc):
    return datetime.fromtimestamp(value, zone).isoformat() if value else None


def assess(message, cs_provisional_close=False):
    normalized = unicodedata.normalize("NFC", message or "").casefold()
    markers = re.findall(r"(?:^|[\n:.!?]\s*)\s*(không có lỗi|không lỗi|có lỗi)\s*(?=[:.!?–-]|$)", normalized)
    marks = {"fault" if marker == "có lỗi" else "no_fault" for marker in markers}
    block = re.search(r"(?:mục|mã) vi phạm\s*:\s*([^\n]*)", normalized)
    codes = list(dict.fromkeys(code.upper() for code in re.findall(r"(?:[1-3][a-c]\.\d+|[a-z]\.\d+\.\d+)\b", block[1] if block else "")))
    if marks == {"fault"}:
        if not codes and re.search(r"\bpod\s*:\s*có lỗi\b.*chỉ có kiện hàng.*không có bối cảnh", normalized):
            codes.append("2A.3")
        return "fault", codes
    no_fault = not codes and (marks == {"no_fault"} or (not marks and cs_provisional_close))
    return ("no_fault" if no_fault else "review"), codes


def cs_temporary_closure(note):
    value = unicodedata.normalize("NFC", note or "").casefold()
    return bool(re.search(r"\bnhận\s+(?:được\s+)?(?:tin|thông\s+tin)\b", value)
                and re.search(r"\btạm\s+(?:đóng|chốt)\s+(?:phiếu|ticket)\b", value))


def normalize_ticket(key, detail, events, checked_at):
    if ticket_id(detail.get("ticket_no")) != key:
        raise ValueError("SPX trả chi tiết của ticket khác.")
    status, created = number(detail.get("ticket_status")), number(detail.get("ctime"))
    resolved = number(detail.get("resolved_time")) if status == 8 else 0
    if not status or not created or (status == 8 and not resolved):
        raise ValueError("Chi tiết SPX thiếu trạng thái hoặc thời gian ticket.")
    closed_by, staff_note, closing_reply = None, None, None
    operator_receipt, rider_receipt = 0, 0
    first_rider_reply = 0
    in_current_closure = bool(resolved)
    operator_fault_evidence = False
    for event in sorted(events, key=lambda row: (number(row.get("ctime")), number(row.get("sequence"))), reverse=True):
        if ticket_id(event.get("ticket_no")) != key:
            raise ValueError("SPX trả thao tác của ticket khác.")
        kind, actor = number(event.get("operate_type")), number(event.get("operator_type_id"))
        occurred = number(event.get("ctime"))
        note = text(event.get("message"), 1200)
        if kind == 7 and actor == 1 and occurred >= created and (not resolved or occurred <= resolved):
            first_rider_reply = occurred
        if kind == 5 and resolved and occurred == resolved:
            closed_by = closed_by or text(event.get("operator"), 200)
            staff_note = staff_note or note
        if kind == 5 and occurred < resolved:
            in_current_closure = False
        if kind != 7 or not note:
            continue
        if actor == 2:
            staff_note = staff_note or note
            if in_current_closure and 0 < occurred <= resolved:
                closing_reply = closing_reply or note
                note_outcome, note_codes = assess(note)
                operator_fault_evidence = operator_fault_evidence or note_outcome == "fault" or bool(note_codes)
        if re.match(r"^khách đã nh[ậâ]n (?:được )?(?:đơn )?hàng(?:[.!,;:]|$)", unicodedata.normalize("NFC", note).casefold()):
            if actor == 2:
                operator_receipt = operator_receipt or occurred
            if actor == 1:
                rider_receipt = rider_receipt or occurred
    if not closed_by and resolved and number(detail.get("last_operate_type")) == 5 and number(detail.get("last_operate_time")) == resolved:
        closed_by = text(detail.get("last_operator"), 200)
    message = text(detail.get("message"), 6000)
    cs_provisional_close = not operator_fault_evidence and cs_temporary_closure(closing_reply)
    outcome, codes = assess(message, cs_provisional_close)
    additional = detail.get("additional") or {}
    rider = number(additional.get("driver_id"))
    return {
        "ticket_no": key, "rider_code": str(rider) if rider else None,
        "reported_on": timestamp(created, VIETNAM)[:10],
        "resolved_on": timestamp(resolved, VIETNAM)[:10] if resolved else None,
        "source_status": status, "outcome": outcome, "violation_codes": codes, "message": message,
        "detail_synced_at": checked_at,
        "ticket_detail": {"sourceTicketNo": detail["ticket_no"],
                          "shipmentNo": text(additional.get("shipment_id"), 100),
                          "assignee": text(detail.get("assignee"), 200), "closedBy": closed_by,
                          "riderResponse": {"openedAt": timestamp(created), "firstReplyAt": timestamp(first_rider_reply)},
                          "resolvedAt": timestamp(resolved), "receiptAt": timestamp(operator_receipt or rider_receipt),
                          "receiptSource": "operator" if operator_receipt else "rider" if rider_receipt else None,
                          "outcomeEvidence": "cs_provisional_close" if cs_provisional_close and outcome == "no_fault" else None,
                          "staffNote": closing_reply if cs_provisional_close else staff_note},
    }


def spx_read(session, endpoint, service, params):
    for attempt in range(3):
        try:
            response = session.post(SPX_API + endpoint, json={
                "service_key": service, "ticket_params": {"is_gray": True, **params},
            }, timeout=(10, 25), allow_redirects=False)
        except requests.RequestException:
            if attempt == 2:
                raise RuntimeError(f"Không kết nối được SPX ({endpoint}).") from None
            wait_before_retry(attempt)
            continue
        body = response.json() if "json" in response.headers.get("content-type", "") else {}
        code = body.get("retcode", body.get("error"))
        if attempt < 2 and (response.status_code in RETRYABLE_HTTP or str(code) in ("429", "90309999")):
            wait_before_retry(attempt, response)
            continue
        if response.status_code != 200 or str(code) != "0" or not isinstance(body.get("data"), dict):
            raise RuntimeError(f"SPX {endpoint}: HTTP {response.status_code}, mã {code if isinstance(code, int) else 'không rõ'}.")
        return body["data"]


def spx_pages(session, endpoint, service, params):
    rows, expected = [], None
    for page in range(1, 501):
        data = spx_read(session, endpoint, service, {**params, "count": PAGE_SIZE, "pageno": page})
        batch, total = data.get("list"), data.get("total")
        if not isinstance(batch, list) or not isinstance(total, int) or total < 0:
            raise ValueError(f"SPX {endpoint} trả phân trang không hợp lệ.")
        # The event endpoint can include all events while reporting total=0.
        if endpoint == "event/list" and total == 0 and page == 1 and len(batch) < PAGE_SIZE:
            return batch
        expected = total if expected is None else expected
        if total != expected or len(batch) != min(PAGE_SIZE, total - len(rows)):
            raise ValueError(f"Danh sách SPX ({endpoint}) thay đổi trong lúc đọc. Hãy chạy lại.")
        rows.extend(batch)
        if len(rows) == total:
            return rows
    raise ValueError(f"SPX {endpoint} vượt giới hạn phân trang.")


def db_tickets(session, url, params):
    cursor = {}
    while True:
        response = session.get(url + "/rider_system_tickets", params={
            "select": "ticket_no", "order": "ticket_no.asc", "limit": PAGE_SIZE, **params, **cursor,
        }, timeout=25, allow_redirects=False)
        if response.status_code != 200:
            raise RuntimeError(f"Không đọc được ticket trên RiderHub (HTTP {response.status_code}).")
        rows = response.json()
        yield from (ticket_id(row["ticket_no"]) for row in rows)
        if len(rows) < PAGE_SIZE:
            return
        cursor = {"ticket_no": "gt." + rows[-1]["ticket_no"]}


def select_tickets(today_rows, prior_open, finished_today, start, end):
    keys = {}
    for row in today_rows:
        key, created = ticket_id(row.get("ticket_no")), number(row.get("ctime"))
        if key in keys or not start <= created <= end:
            raise ValueError("SPX trả ticket trùng hoặc có ngày tạo ngoài hôm nay.")
        keys[key] = number(row.get("ticket_status"))
    today = [key for key, status in keys.items() if status != 8 or key not in finished_today]
    return today, sorted(set(prior_open) - keys.keys())


def older_open_tickets(rows, start):
    keys = set()
    for row in rows:
        key, created = ticket_id(row.get("ticket_no")), number(row.get("ctime"))
        if not created or number(row.get("ticket_status")) not in OPEN_STATUSES:
            raise ValueError("SPX trả ticket thiếu ngày tạo hoặc đã chốt trong danh sách đang mở.")
        if created < start:
            keys.add(key)
    return keys


def publish(session, url, batch):
    if not batch:
        return 0
    response = session.post(url + "/rpc/sync_rider_system_ticket_details", json={"ticket_rows": batch},
                            timeout=30, allow_redirects=False)
    if response.status_code != 200:
        raise RuntimeError(f"Không lưu được chi tiết ticket (HTTP {response.status_code}). Có thể chạy lại an toàn.")
    batch.clear()
    return response.json()


def read_ticket(session, key):
    checked_at = datetime.now(timezone.utc).isoformat()
    detail = spx_read(session, "detail/insensitive", "ticket:GetSingleTicket", {"ticket_no": key})
    if ticket_id(detail.get("ticket_no")) != key:
        raise ValueError("SPX trả chi tiết của ticket khác.")
    events = spx_pages(session, "event/list", "ticket:ListSingleTicketEvents", {
        "ticket_no": detail["ticket_no"], "order_by": "ctime",
    })
    return normalize_ticket(key, detail, events, checked_at)


def run(settings):
    if not settings.supabase_url or not settings.supabase_key:
        raise RuntimeError("SDD Web Data chưa cấu hình Supabase.")
    url = settings.supabase_url + "/rest/v1"
    client = SpxClient(settings)
    try:
        with requests.Session() as db:
            db.headers.update({"apikey": settings.supabase_key, "Authorization": "Bearer " + settings.supabase_key})
            session = client.session()
            now = datetime.now(VIETNAM)
            day = now.date().isoformat()
            start, end = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()), int(now.timestamp())
            earlier = list(db_tickets(db, url, {"source_status": "neq.8", "or": f"(reported_on.lt.{day},reported_on.is.null)"}))
            finished = set(db_tickets(db, url, {"source_status": "eq.8", "reported_on": f"eq.{day}",
                                              "ticket_detail->riderResponse": "not.is.null"}))
            rows = spx_pages(session, "list", "ticket:SearchTicket", {"order_by": "-ctime", "ctime": f"{start},{end}", "ticket_info_level": 4})
            open_rows = spx_pages(session, "list", "ticket:SearchTicket", {
                "order_by": "ticket_status,-ctime", "ticket_status": OPEN_STATUSES, "ticket_info_level": 4,
            })
            today, backlog = select_tickets(rows, set(earlier) | older_open_tickets(open_rows, start), finished, start, end)
            print(f"{day}: {len(today)} ticket hôm nay, {len(backlog)} ticket cũ còn mở.", flush=True)
            batch, saved, resolved, receipts = [], 0, 0, 0
            try:
                for processed, key in enumerate(today + backlog, 1):
                    record = read_ticket(session, key)
                    batch.append(record)
                    resolved += record["source_status"] == 8
                    receipts += bool(record["ticket_detail"]["receiptAt"])
                    if len(batch) == 10:
                        saved += publish(db, url, batch)
                        print(f"Đã kiểm tra {processed}/{len(today) + len(backlog)} ticket.", flush=True)
                    time.sleep(0.35)
            except (RuntimeError, ValueError, requests.RequestException):
                if 0 < len(batch) < 10:
                    saved += publish(db, url, batch)
                print(f"Đã lưu {saved} ticket được xác minh trước khi dừng.", flush=True)
                raise
            saved += publish(db, url, batch)
            print(json.dumps({"saved": saved, "resolved": resolved, "receipt_confirmed": receipts}), flush=True)
    finally:
        client.close()


if __name__ == "__main__":
    try:
        run(Settings.load())
    except requests.RequestException:
        sys.exit("Lỗi kết nối khi đồng bộ Ticket Management.")
    except (RuntimeError, ValueError) as error:
        sys.exit(str(error))
