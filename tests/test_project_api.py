import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

OUTREACH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OUTREACH))

import app
import customer_projects
import mail_accounts
import send_cold_email as core
import store


class ProjectApiRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        base = cls.root / "outreach"
        base.mkdir()
        (base / "leads.csv").write_text("id,company,email\nL1,ACME,a@example.com\n", encoding="utf-8")
        (base / "leads_state.json").write_text('{"leads": {}}\n', encoding="utf-8")
        (base / "batches.json").write_text('{"batches": []}\n', encoding="utf-8")
        (base / "templates.json").write_text('{"templates": [], "strategy": "rotate"}\n', encoding="utf-8")
        (base / "sent_log.csv").write_text("", encoding="utf-8")
        (base / "config.json").write_text(json.dumps({
            "sender_email": "sales@example.com", "sender_name": "Mr. Yao",
            "company_name": "Jianli Bicycle", "signature": "Best regards",
            "send_channel": "gmail_api", "gmail_api": {"refresh_token": "rt"},
        }), encoding="utf-8")
        cls.original_store = {k: getattr(store, k) for k in
                              ("LEADS_PATH", "STATE_PATH", "BATCHES_PATH", "TEMPLATES_PATH")}
        cls.original_log = core.LOG_PATH
        cls.patchers = [
            patch.object(customer_projects, "BASE", base),
            patch.object(customer_projects, "PROJECTS_FILE", cls.root / "projects.json"),
            patch.object(customer_projects, "PROJECTS_DIR", cls.root / "projects"),
            patch.object(mail_accounts, "ACCOUNTS_PATH", cls.root / "mail_accounts.json"),
            patch.object(mail_accounts, "LEGACY_CONFIG_PATH", base / "config.json"),
            patch.object(app, "CONFIG_PATH", base / "config.json"),
        ]
        for item in cls.patchers:
            item.start()
        customer_projects.active_project()
        app.apply_project_context()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        for key, value in cls.original_store.items():
            setattr(store, key, value)
        core.configure_log_path(cls.original_log)
        for item in reversed(cls.patchers):
            item.stop()
        cls.tmp.cleanup()

    def call(self, path, data=None):
        body = None if data is None else json.dumps(data).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=body, method="POST" if data is not None else "GET")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def test_01_create_and_switch_projects_isolates_leads(self):
        _, initial = self.call("/api/projects")
        first = next(x for x in initial["projects"] if x["id"] == initial["active_project_id"])
        # 新结构：先建项目，再在该项目内添加邮箱并绑定。
        _, created = self.call("/api/projects", {
            "name": "第二客户项目", "industry": "家纺", "products": "毛巾",
            "sender_name": "李经理",
        })
        second = created["project"]
        self.assertNotEqual(first["id"], second["id"])
        account = mail_accounts.save_account({
            "label": "第二品牌", "provider": "aliyun", "sender_email": "second@example.com",
            "sender_name": "李经理", "app_password": "secret", "project_id": second["id"],
        })
        _, bound = self.call("/api/projects", {"id": second["id"], "account_id": account["id"]})
        self.assertEqual(account["id"], bound["project"]["account_id"])

        status, _ = self.call("/api/projects/activate", {"id": second["id"]})
        self.assertEqual(200, status)
        _, overview = self.call("/api/overview")
        self.assertEqual(second["id"], overview["project"]["id"])
        self.assertEqual(0, overview["counts"]["total"])

        status, _ = self.call("/api/projects/activate", {"id": first["id"]})
        self.assertEqual(200, status)
        _, overview = self.call("/api/overview")
        self.assertEqual(first["id"], overview["project"]["id"])
        self.assertEqual(1, overview["counts"]["total"])


if __name__ == "__main__":
    unittest.main()
