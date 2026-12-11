from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import unittest


spec = spec_from_file_location("sync_ticket_management", Path(__file__).resolve().parents[1] / "snapshot_jobs/ticket-management-sync.py")
sync = module_from_spec(spec)
spec.loader.exec_module(sync)


class TicketManagementSyncTests(unittest.TestCase):
    def test_targets_today_and_previous_open_tickets(self):
        old_from_spx = sync.older_open_tickets([
            {"ticket_no": "TLIVREOPENEDOLD", "ctime": 80, "ticket_status": 4},
            {"ticket_no": "TLIVNEW", "ctime": 120, "ticket_status": 4},
        ], 100)
        today, older = sync.select_tickets([
            {"ticket_no": "tlivnew", "ctime": 120, "ticket_status": 8},
            {"ticket_no": "TLIVDONE", "ctime": 120, "ticket_status": 8},
            {"ticket_no": "TLIVREOPEN", "ctime": 120, "ticket_status": 4},
        ], old_from_spx | {"TLIVOLD", "TLIVNEW"}, {"TLIVDONE", "TLIVREOPEN"}, 100, 130)
        self.assertEqual(today, ["TLIVNEW", "TLIVREOPEN"])
        self.assertEqual(older, ["TLIVOLD", "TLIVREOPENEDOLD"])

    def test_resolver_and_recipient_confirmation_are_tagged_separately(self):
        ticket = {"ticket_no": "TLIVExample", "ticket_status": 8, "assignee": "Assigned operator",
                  "ctime": 1796173200, "resolved_time": 1796173300, "additional": {"shipment_id": "VNFixture123"}}
        history = [
            {"ticket_no": "tlivexample", "ctime": 1796173300, "operate_type": 5, "operator": "Closing operator"},
            {"ticket_no": "tlivexample", "ctime": 1796173240, "operate_type": 7, "operator_type_id": 1,
             "message": "Khách đã nhân đơn hàng, khiếu nại nhầm."},
        ]
        result = sync.normalize_ticket("TLIVEXAMPLE", ticket, history, "2026-12-02T12:00:00+00:00")
        detail = result["ticket_detail"]
        self.assertEqual(result["ticket_no"], "TLIVEXAMPLE")
        self.assertEqual(detail["sourceTicketNo"], "TLIVExample")
        self.assertEqual(detail["shipmentNo"], "VNFixture123")
        self.assertEqual(detail["assignee"], "Assigned operator")
        self.assertEqual(detail["closedBy"], "Closing operator")
        self.assertEqual(detail["receiptAt"], sync.timestamp(1796173240))
        self.assertEqual(detail["receiptSource"], "rider")
        self.assertEqual(detail["riderResponse"]["firstReplyAt"], sync.timestamp(1796173240))
        unconfirmed = sync.normalize_ticket("TLIVEXAMPLE", ticket, history[:1], result["detail_synced_at"])
        self.assertIsNone(unconfirmed["ticket_detail"]["receiptAt"])
        self.assertIsNone(unconfirmed["ticket_detail"]["riderResponse"]["firstReplyAt"])
        with self.assertRaisesRegex(ValueError, "ticket khác"):
            sync.normalize_ticket("TLIVDIFFERENT", ticket, [], result["detail_synced_at"])

    def test_cs_temporary_closure_requires_a_resolved_ticket_and_a_cs_reply(self):
        ticket = {"ticket_no": "TLIVClosure", "ticket_status": 8, "ctime": 1796173200,
                  "resolved_time": 1796173300, "message": "Khách báo chưa nhận hàng."}
        cs_reply = {"ticket_no": "TLIVClosure", "ctime": 1796173297, "operate_type": 7, "operator_type_id": 2,
                    "message": "Cs nhận tin, xin tạm đóng phiếu. Trường hợp cần xác minh thêm sẽ tạo lại phiếu mới."}
        resolve = {"ticket_no": "TLIVClosure", "ctime": 1796173300, "operate_type": 5, "operator_type_id": 2}

        def classify(detail, events):
            return sync.normalize_ticket("TLIVCLOSURE", detail, events, "2026-12-02T12:00:00+00:00")

        closed = classify(ticket, [cs_reply, resolve])
        self.assertEqual(closed["outcome"], "no_fault")
        self.assertEqual(closed["ticket_detail"]["outcomeEvidence"], "cs_provisional_close")
        self.assertEqual(closed["ticket_detail"]["staffNote"], cs_reply["message"])
        self.assertEqual(classify({**ticket, "ticket_status": 4}, [cs_reply])["outcome"], "review")
        self.assertEqual(classify(ticket, [{**cs_reply, "operator_type_id": 1}, resolve])["outcome"], "review")
        self.assertEqual(classify(ticket, [cs_reply, {**resolve, "ctime": 1796173298}, resolve])["outcome"], "review")
        earlier_fault = {**cs_reply, "ctime": 1796173290, "message": "Có lỗi: Rider giao nhầm."}
        self.assertEqual(classify(ticket, [earlier_fault, cs_reply, resolve])["outcome"], "review")
        self.assertEqual(classify({**ticket, "message": "Có lỗi: Rider giao nhầm."}, [cs_reply, resolve])["outcome"], "fault")


if __name__ == "__main__":
    unittest.main()
