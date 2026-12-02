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
import ai_writer
import collect
import customer_projects
import mail_accounts
import send_cold_email as core
import store


class ProjectScopeApiTests(unittest.TestCase):
    """采集方案、线索导入都必须绑定客户项目，不能串到别的项目。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        base = cls.root / "outreach"
        base.mkdir()
        (base / "leads.csv").write_text(
            "id,company,email\nL1,ACME,a@example.com\n", encoding="utf-8")
        (base / "leads_state.json").write_text('{"leads": {}}\n', encoding="utf-8")
        (base / "batches.json").write_text('{"batches": []}\n', encoding="utf-8")
        (base / "templates.json").write_text('{"templates": [], "strategy": "rotate"}\n',
                                             encoding="utf-8")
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
            patch.object(collect, "SCHEMES_PATH", cls.root / "collect_schemes.json"),
            patch.object(ai_writer, "CONFIG_PATH", cls.root / "ai_config.json"),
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
        req = urllib.request.Request(self.base + path, data=body,
                                     method="POST" if data is not None else "GET")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))

    def new_project(self, name):
        _, data = self.call("/api/projects", {"name": name, "sender_name": "测试"})
        return data["project"]

    def activate(self, project_id):
        self.call("/api/projects/activate", {"id": project_id})

    def current_id(self):
        _, data = self.call("/api/projects")
        return data["active_project_id"]

    def test_01_schemes_are_scoped_to_project(self):
        home = self.current_id()
        status, created = self.call("/api/collect/schemes", {
            "name": "方案甲", "product": "自行车", "origin": "中国", "trade": "进口",
        })
        self.assertEqual(200, status)
        scheme_id = created["scheme"]["id"]
        self.assertEqual(home, created["scheme"]["project_id"])

        other = self.new_project("方案隔离项目")
        self.activate(other["id"])
        _, scoped = self.call("/api/collect/schemes")
        self.assertFalse(any(x["id"] == scheme_id for x in scoped["schemes"]))

        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.call("/api/collect/schemes", {"id": scheme_id, "delete": True})
        self.assertEqual(400, caught.exception.code)

        self.activate(home)
        _, back = self.call("/api/collect/schemes")
        self.assertTrue(any(x["id"] == scheme_id for x in back["schemes"]))

    def test_02_import_rejects_source_project_mismatch(self):
        home = self.current_id()
        other = self.new_project("来源校验项目")
        self.activate(other["id"])
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.call("/api/leads/import_rows", {
                "records": [{"company": "MISMATCH", "email": "mismatch@example.com"}],
                "source_project_id": home,
            })
        self.assertEqual(400, caught.exception.code)
        self.assertIn("来源项目", json.loads(caught.exception.read().decode("utf-8"))["error"])
        self.activate(home)

    def test_03_cross_project_duplicate_needs_confirm(self):
        home = self.current_id()
        other = self.new_project("跨项目重复项目")
        self.activate(other["id"])
        _, first = self.call("/api/leads/import_rows", {
            "records": [{"company": "ACME", "email": "a@example.com"}],
        })
        self.assertTrue(first.get("need_confirm"))
        self.assertTrue(first["cross_project"])
        self.assertGreaterEqual(first["cross_project"][0]["count"], 1)

        _, second = self.call("/api/leads/import_rows", {
            "records": [{"company": "ACME", "email": "a@example.com"}],
            "allow_cross_project": True,
        })
        self.assertFalse(second.get("need_confirm"))
        self.assertEqual(1, second.get("added"))
        self.activate(home)


    def test_04_ai_config_masks_key_and_reports_status(self):
        status, saved = self.call("/api/ai/config", {
            "enabled": True, "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash", "api_key": "sk-live-secret",
        })
        self.assertEqual(200, status)
        self.assertTrue(saved["key_set"])
        self.assertNotIn("sk-live-secret", json.dumps(saved))
        _, state = self.call("/api/ai/status")
        self.assertTrue(state["enabled"])
        self.assertTrue(state["key_set"])
        self.assertNotIn("min_words", state)
        self.assertNotIn("max_words", state)
        self.assertEqual("deepseek-flash", state["model"])


    def test_05_ai_requires_key_when_enabled(self):
        self.call("/api/ai/config", {"enabled": False, "clear_key": True})
        self.assertEqual("", app.ai_readiness_error())
        self.call("/api/ai/config", {"enabled": True})
        self.assertIn("API Key", app.ai_readiness_error())
        self.call("/api/ai/config", {"enabled": False})
        self.assertEqual("", app.ai_readiness_error())


    def test_06_writing_rules_api_scopes_and_merge(self):
        status, state = self.call("/api/writing-rules", None)
        self.assertEqual(200, status)
        self.assertTrue(state["global"]["structure"])
        self.assertEqual("inherit", state["project"]["mode"])
        self.call("/api/writing-rules/project", {"mode": "override", "structure": "项目结构"})
        status, state = self.call("/api/writing-rules", None)
        self.assertEqual("override", state["project"]["mode"])
        self.assertEqual("项目结构", state["effective"]["structure"])
        self.call("/api/writing-rules/project", {"mode": "inherit", "avoid": "项目禁止项"})
        status, state = self.call("/api/writing-rules", None)
        self.assertIn("项目禁止项", state["effective"]["avoid"])
        self.assertIn("认证", state["effective"]["avoid"])


class ProjectDeleteTests(unittest.TestCase):
    """删除项目要同时清理数据目录与归属邮箱，且至少保留一个项目。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "config.json").write_text("{}", encoding="utf-8")
        self.patchers = [
            patch.object(customer_projects, "BASE", self.root),
            patch.object(customer_projects, "PROJECTS_FILE", self.root / "projects.json"),
            patch.object(customer_projects, "PROJECTS_DIR", self.root / "projects"),
            patch.object(mail_accounts, "ACCOUNTS_PATH", self.root / "mail_accounts.json"),
            patch.object(mail_accounts, "LEGACY_CONFIG_PATH", self.root / "config.json"),
        ]
        for item in self.patchers:
            item.start()
        self.first = customer_projects.active_project()

    def tearDown(self):
        for item in reversed(self.patchers):
            item.stop()
        self.tmp.cleanup()

    def test_delete_removes_project_data_and_accounts(self):
        second = customer_projects.save_project({"name": "待删除项目"})
        account = mail_accounts.save_account({
            "label": "临时邮箱", "provider": "aliyun", "sender_email": "del@example.com",
            "sender_name": "X", "app_password": "secret", "project_id": second["id"],
        })
        customer_projects.save_project({"id": second["id"], "account_id": account["id"]})
        data_dir = customer_projects.data_dir(second["id"])
        self.assertTrue(data_dir.exists())

        customer_projects.delete_project(second["id"])
        self.assertIsNone(customer_projects.get_project(second["id"]))
        self.assertIsNone(mail_accounts.get_account(account["id"]))
        self.assertFalse(data_dir.exists())
        self.assertIsNotNone(customer_projects.active_project())

    def test_last_project_cannot_be_deleted(self):
        with self.assertRaisesRegex(RuntimeError, "至少要保留"):
            customer_projects.delete_project(self.first["id"])


if __name__ == "__main__":
    unittest.main()
