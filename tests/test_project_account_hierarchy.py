import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

OUTREACH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OUTREACH))

import app
import customer_projects
import mail_accounts


class ProjectAccountHierarchyTests(unittest.TestCase):
    """客户项目是顶层容器：邮箱归属于项目，不能跨项目借用。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        (cls.root / "config.json").write_text(json.dumps({
            "sender_email": "legacy@gmail.com",
            "sender_name": "Legacy",
            "send_channel": "gmail_api",
            "gmail_api": {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt"},
        }), encoding="utf-8")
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
        cls.first = customer_projects.active_project()
        customer_projects.assign_orphan_accounts(cls.first["id"])

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        for item in reversed(cls.patchers):
            item.stop()
        cls.tmp.cleanup()

    def call(self, path, data=None):
        body = None if data is None else json.dumps(data).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=body,
                                     method="POST" if data is not None else "GET")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def new_project(self, name):
        _, data = self.call("/api/projects", {"name": name, "sender_name": "测试负责人"})
        return data["project"]

    def activate(self, project_id):
        self.call("/api/projects/activate", {"id": project_id})

    def test_project_can_be_created_before_any_account(self):
        project = self.new_project("先建项目后配邮箱")
        self.assertEqual("", project["account_id"])
        self.assertFalse(project["account_bound"])

    def test_accounts_are_scoped_to_the_current_project(self):
        project = self.new_project("项目账户隔离")
        self.activate(project["id"])
        _, state = self.call("/api/accounts")
        self.assertEqual(0, len(state["accounts"]))
        _, overview = self.call("/api/overview")
        self.assertTrue(overview["config"]["account_required"])
        self.assertIn("还没有绑定发件邮箱", overview["config"]["account_ready_error"])
        self.activate(self.first["id"])
        _, first_state = self.call("/api/accounts")
        self.assertEqual(1, len(first_state["accounts"]))

    def test_new_account_belongs_to_project_and_autobinds(self):
        project = self.new_project("自动绑定邮箱")
        self.activate(project["id"])
        status, added = self.call("/api/accounts", {
            "label": "本项目阿里邮箱", "provider": "aliyun",
            "sender_email": "own@example.com", "sender_name": "负责人",
            "app_password": "client-secret",
        })
        self.assertEqual(200, status)
        account = next(x for x in added["accounts"] if x["sender_email"] == "own@example.com")
        self.assertEqual(project["id"], account["project_id"])
        self.assertEqual(account["id"], added["project"]["account_id"])
        self.assertEqual(1, len(added["accounts"]))

        # 切回首个项目时看不到这个账户。
        self.activate(self.first["id"])
        _, first_state = self.call("/api/accounts")
        self.assertFalse(any(x["sender_email"] == "own@example.com" for x in first_state["accounts"]))

    def test_cannot_borrow_another_projects_account(self):
        project = self.new_project("借用他人邮箱")
        self.activate(project["id"])
        other = mail_accounts.list_accounts(self.first["id"])[0]
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.call("/api/accounts/activate", {"id": other["id"]})
        self.assertEqual(400, caught.exception.code)
        detail = json.loads(caught.exception.read().decode("utf-8"))
        self.assertIn("另一个客户项目", detail["error"])

    def test_account_cannot_be_added_to_another_project_id(self):
        project = self.new_project("越权添加邮箱")
        self.activate(project["id"])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.call("/api/accounts", {
                "label": "越权账户", "provider": "aliyun",
                "sender_email": "cross@example.com", "sender_name": "X",
                "app_password": "secret", "project_id": self.first["id"],
            })
        self.assertEqual(400, caught.exception.code)
        detail = json.loads(caught.exception.read().decode("utf-8"))
        self.assertIn("已保存的当前客户项目", detail["error"])
        self.activate(self.first["id"])

    def test_send_is_blocked_until_project_has_account(self):
        project = self.new_project("未绑定邮箱禁止发信")
        self.activate(project["id"])
        with patch.object(app, "preview_mode", return_value=False):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.call("/api/send/start", {})
        self.assertEqual(400, caught.exception.code)
        detail = json.loads(caught.exception.read().decode("utf-8"))
        self.assertIn("还没有绑定发件邮箱", detail["error"])
        self.activate(self.first["id"])


if __name__ == "__main__":
    unittest.main()
