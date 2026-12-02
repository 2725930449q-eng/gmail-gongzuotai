import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

OUTREACH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OUTREACH))

import app
import customer_projects
import mail_accounts
import sender


class AccountApiRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        legacy = {
            "sender_email": "legacy@gmail.com",
            "sender_name": "Legacy",
            "send_channel": "gmail_api",
            "gmail_api": {
                "client_id": "client-id",
                "client_secret": "client-secret",
                "refresh_token": "refresh-token",
            },
        }
        (cls.root / "config.json").write_text(json.dumps(legacy), encoding="utf-8")
        cls.patchers = [
            patch.object(mail_accounts, "ACCOUNTS_PATH", cls.root / "mail_accounts.json"),
            patch.object(mail_accounts, "LEGACY_CONFIG_PATH", cls.root / "config.json"),
            patch.object(app, "CONFIG_PATH", cls.root / "config.json"),
            patch.object(customer_projects, "PROJECTS_FILE", cls.root / "projects.json"),
            patch.object(customer_projects, "PROJECTS_DIR", cls.root / "projects"),
        ]
        for item in cls.patchers:
            item.start()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port
        # 新结构需要客户项目上下文：初始化首个项目并把历史账户认领进去。
        cls.project = customer_projects.active_project()
        customer_projects.assign_orphan_accounts(cls.project["id"])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        for item in cls.patchers:
            item.stop()
        cls.tmp.cleanup()

    def call(self, path, data=None):
        body = None if data is None else json.dumps(data).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=body, method="POST" if data is not None else "GET")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def test_01_migrated_account_is_public_and_secret_free(self):
        status, data = self.call("/api/accounts")
        self.assertEqual(200, status)
        self.assertEqual(1, len(data["accounts"]))
        rendered = json.dumps(data)
        self.assertNotIn("refresh-token", rendered)
        self.assertNotIn("client-secret", rendered)
        self.assertTrue(data["accounts"][0]["gmail"]["authorized"])
        self.assertEqual("gmail_api", data["accounts"][0]["send_channel"])

    def test_02_add_switch_and_delete_accounts_without_secret_leak(self):
        status, added = self.call("/api/accounts", {
            "label": "阿里销售", "provider": "aliyun", "sender_email": "sales@example.com",
            "sender_name": "Sales", "app_password": "smtp-secret",
        })
        self.assertEqual(200, status)
        ali = next(x for x in added["accounts"] if x["sender_email"] == "sales@example.com")
        self.assertNotIn("smtp-secret", json.dumps(added))
        self.assertEqual("smtp.qiye.aliyun.com", ali["smtp_host"])

        status, switched = self.call("/api/accounts/activate", {"id": ali["id"]})
        self.assertEqual(200, status)
        self.assertEqual(ali["id"], switched["active_account_id"])

        status, remaining = self.call("/api/accounts/delete", {"id": ali["id"]})
        self.assertEqual(200, status)
        self.assertEqual("legacy@gmail.com",
                         next(x for x in remaining["accounts"] if x["id"] == remaining["active_account_id"])["sender_email"])

    def test_04_smtp_test_only_logs_in_and_never_sends(self):
        _, added = self.call("/api/accounts", {
            "label": "腾讯测试", "provider": "tencent", "sender_email": "tx@example.com",
            "sender_name": "TX", "app_password": "client-code",
        })
        account = next(x for x in added["accounts"] if x["sender_email"] == "tx@example.com")
        fake = Mock()
        with patch.object(app.core, "make_smtp", return_value=fake) as make_smtp:
            status, result = self.call("/api/accounts/test", {"id": account["id"]})
        self.assertEqual(200, status)
        self.assertTrue(result["ok"])
        self.assertEqual("smtp", result["channel"])
        fake.login.assert_called_once_with("tx@example.com", "client-code")
        fake.send_message.assert_not_called()
        fake.quit.assert_called_once()
        make_smtp.assert_called_once()

    def test_03_sending_blocks_all_account_changes(self):
        _, state = self.call("/api/accounts")
        gmail = next(x for x in state["accounts"] if x["provider"] == "gmail")
        sender.STATE["running"] = True
        try:
            request = urllib.request.Request(
                self.base + "/api/accounts/activate",
                data=json.dumps({"id": gmail["id"]}).encode("utf-8"),
                headers={"Content-Type": "application/json"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(request, timeout=5)
            self.assertEqual(400, caught.exception.code)
            detail = json.loads(caught.exception.read().decode("utf-8"))
            self.assertIn("正在发送中", detail["error"])
        finally:
            sender.STATE["running"] = False


if __name__ == "__main__":
    unittest.main()
