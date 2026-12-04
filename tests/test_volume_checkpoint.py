from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch
import requests

from sdd_data.volume_checkpoint import fetch_resumable, publish_resumable, clear_completed, directory


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = SimpleNamespace(station_id="4232", supabase_url="https://test.invalid", areas=("KV1",), workers=1, batch_size=1)
        self.client = SimpleNamespace(settings=self.settings, api_url="https://spx.invalid/search", checkpoint_root=Path(self.temp.name))
        self.day = "2026-11-30"

    def test_fetch_restarts_only_the_missing_batch_after_timeout(self):
        self.client.read_window = Mock(side_effect=[{"total": 1, "list": [{"shipment_id": "one", "create_time": 1}]}, requests.Timeout("timeout")])
        with self.assertRaises(requests.Timeout):
            fetch_resumable(self.client, self.day, 0, 7199)
        self.client.read_window = Mock(return_value={"total": 1, "list": [{"shipment_id": "two", "create_time": 3601}]})
        rows = fetch_resumable(self.client, self.day, 0, 7199)
        self.assertEqual([r["shipment_id"] for r in rows], ["one", "two"])
        self.client.read_window.assert_called_once_with("pickup", 3600, 7199)

    def test_large_windows_are_split_and_do_not_publish_partial_results(self):
        def read(kind, left, right):
            if left != right:
                return {"total": 300, "list": [{"shipment_id": "probe"}]}
            return {"total": 1, "list": [{"shipment_id": str(left)}]}
        self.client.read_window = Mock(side_effect=read)
        rows = fetch_resumable(self.client, self.day, 0, 1)
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.client.read_window.call_count, 3)
        fetch_resumable(self.client, self.day, 0, 1)
        self.assertEqual(self.client.read_window.call_count, 3)

    def test_next_current_day_run_extends_the_saved_snapshot(self):
        self.client.read_window = Mock(side_effect=lambda kind, left, right: {"total": 1, "list": [{"shipment_id": str(left)}]})
        fetch_resumable(self.client, self.day, 0, 100)
        rows = fetch_resumable(self.client, self.day, 0, 200)
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.client.read_window.call_args.args, ("pickup", 101, 200))

    def test_duplicate_ids_across_batches_refuse_the_snapshot_and_invalidate_it(self):
        self.client.read_window = Mock(return_value={"total": 1, "list": [{"shipment_id": "duplicate"}]})
        with self.assertRaisesRegex(RuntimeError, "identities changed"):
            fetch_resumable(self.client, self.day, 0, 7199)
        self.client.read_window.side_effect = lambda kind, left, right: {"total": 1, "list": [{"shipment_id": str(left)}]}
        self.assertEqual(len(fetch_resumable(self.client, self.day, 0, 7199)), 2)

    def test_checkpoints_do_not_cross_stations_or_dates(self):
        path = directory(self.client, self.day)
        self.settings.station_id = "other"
        self.assertNotEqual(path, directory(self.client, self.day))
        self.assertNotEqual(path, directory(self.client, "2026-12-01"))

    def store(self):
        return SimpleNamespace(settings=self.settings, checkpoint_root=Path(self.temp.name),
            existing_ids=Mock(return_value={"obsolete"}), request=Mock(), scope=lambda day, kind: {"report_date": "eq." + day})

    def test_publication_resumes_and_defers_deletion_until_all_upserts_succeed(self):
        store = self.store()
        rows = [{"summary_id": "a"}, {"summary_id": "b"}, {"summary_id": "c"}]
        store.request.side_effect = [None, requests.Timeout("write timeout")]
        with self.assertRaises(requests.Timeout):
            publish_resumable(store, self.day, rows)
        self.assertFalse(any(c.args[0] == "DELETE" for c in store.request.call_args_list))
        store.request.reset_mock(side_effect=True)
        result = publish_resumable(store, self.day, list(reversed(rows)))
        self.assertEqual(result, {"upserted": 3, "stale_removed": 1})
        self.assertEqual([c.args[3][0]["summary_id"] for c in store.request.call_args_list if c.args[0] == "POST"], ["b", "c"])
        self.assertEqual(store.request.call_args_list[-1].args[0], "DELETE")
        store.existing_ids.assert_called_once()

    def test_cleanup_only_happens_when_the_caller_confirms_full_success(self):
        self.client.read_window = Mock(return_value={"total": 0, "list": []})
        fetch_resumable(self.client, self.day, 0, 1)
        store = self.store()
        publish_resumable(store, self.day, [{"summary_id": "a"}])
        self.assertTrue((directory(self.client, self.day) / "fetch.sqlite3").exists())
        clear_completed(self.client, store, self.day)
        self.assertFalse((directory(self.client, self.day) / "fetch.sqlite3").exists())

    def test_runner_retains_timeout_cause_for_automatic_fetch_retry(self):
        from sdd_data.runner import run
        from sdd_data.retry import retry_reason
        source = Mock()
        source.fetch.side_effect = requests.ReadTimeout("temporary")
        with patch("sdd_data.runner.SpxClient", return_value=source), patch("sdd_data.runner.load_coverage", return_value={}), patch("sdd_data.runner.load_seller_wards", return_value={}):
            with self.assertRaises(RuntimeError) as error:
                run(self.settings, "pickup", self.day, root=Path(self.temp.name))
        self.assertEqual(retry_reason(error.exception), "timeout")


if __name__ == "__main__":
    unittest.main()
