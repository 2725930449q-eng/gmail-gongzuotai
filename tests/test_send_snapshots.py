import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

OUTREACH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OUTREACH))

import send_snapshots


class SendSnapshotTests(unittest.TestCase):
    """发送快照按批次隔离，重试保留最后结果，摘要不带正文。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "send_snapshots.jsonl"
        self.patcher = patch.object(send_snapshots, "SNAPSHOT_PATH", self.path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_append_and_read_by_batch(self):
        send_snapshots.append({"batch_id": "B1", "lead_id": "L1", "email": "a@example.com",
                               "subject": "Hi A", "body": "Hello A", "status": "sent"})
        send_snapshots.append({"batch_id": "B2", "lead_id": "L1", "email": "b@example.com",
                               "subject": "Hi B", "body": "Hello B", "status": "failed"})
        self.assertEqual("Hello A", send_snapshots.get("B1", "L1")["body"])
        self.assertEqual("Hello B", send_snapshots.get("B2", "L1")["body"])
        summary = list(send_snapshots.summaries("B1").values())[0]
        self.assertEqual("Hi A", summary["subject"])
        self.assertNotIn("body", summary)

    def test_retry_keeps_latest_result(self):
        send_snapshots.append({"batch_id": "B1", "lead_id": "L1", "status": "failed", "body": "v1"})
        send_snapshots.append({"batch_id": "B1", "lead_id": "L1", "status": "sent", "body": "v2"})
        latest = send_snapshots.get("B1", "L1")
        self.assertEqual("sent", latest["status"])
        self.assertEqual("v2", latest["body"])
        self.assertEqual(1, len(send_snapshots.summaries("B1")))

    def test_broken_line_is_skipped(self):
        self.path.write_text(
            '{"batch_id":"B1","lead_id":"L1","body":"ok"}\nnot-json\n', encoding="utf-8")
        self.assertEqual("ok", send_snapshots.get("B1", "L1")["body"])


if __name__ == "__main__":
    unittest.main()
