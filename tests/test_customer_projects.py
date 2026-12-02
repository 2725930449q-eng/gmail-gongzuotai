import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

OUTREACH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OUTREACH))

import customer_projects
import mail_accounts


class CustomerProjectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.base = self.root / "outreach"
        self.base.mkdir()
        (self.base / "leads.csv").write_text("id,company,email\nL1,ACME,a@example.com\n", encoding="utf-8")
        (self.base / "leads_state.json").write_text('{"leads": {}}\n', encoding="utf-8")
        (self.base / "batches.json").write_text('{"batches": []}\n', encoding="utf-8")
        (self.base / "templates.json").write_text('{"templates": [], "strategy": "rotate"}\n', encoding="utf-8")
        (self.base / "sent_log.csv").write_text("timestamp,email\n", encoding="utf-8")
        (self.base / "config.json").write_text(json.dumps({
            "company_name": "Jianli Bicycle", "signature": "Best regards,\nMr. Yao",
            "your_city": "Hebei", "sender_name": "Mr. Yao",
        }), encoding="utf-8")
        self.projects_file = self.root / "projects.json"
        self.projects_dir = self.root / "projects"
        self.accounts_file = self.root / "mail_accounts.json"
        self.account_cfg = self.root / "account-config.json"
        self.patchers = [
            patch.object(customer_projects, "BASE", self.base),
            patch.object(customer_projects, "PROJECTS_FILE", self.projects_file),
            patch.object(customer_projects, "PROJECTS_DIR", self.projects_dir),
            patch.object(mail_accounts, "ACCOUNTS_PATH", self.accounts_file),
            patch.object(mail_accounts, "LEGACY_CONFIG_PATH", self.account_cfg),
        ]
        for item in self.patchers:
            item.start()
        self.account_cfg.write_text(json.dumps({
            "sender_email": "sales@example.com", "sender_name": "Mr. Yao",
            "send_channel": "gmail_api", "gmail_api": {"refresh_token": "rt"},
        }), encoding="utf-8")

    def tearDown(self):
        for item in reversed(self.patchers):
            item.stop()
        self.tmp.cleanup()

    def test_bootstrap_creates_first_project_and_copies_legacy_data(self):
        project = customer_projects.active_project()
        self.assertEqual("现有 Gmail", project["name"])
        self.assertEqual("sales@example.com", mail_accounts.get_account(project["account_id"])["sender_email"])
        data_dir = customer_projects.active_data_dir()
        self.assertTrue((data_dir / "leads.csv").exists())
        self.assertEqual((self.base / "leads.csv").read_bytes(), (data_dir / "leads.csv").read_bytes())
        self.assertEqual(project["id"], customer_projects.active_project_id())

    def test_new_project_has_isolated_files_and_own_account(self):
        first = customer_projects.active_project()
        # 新流程：先建项目，再在项目内添加邮箱并绑定。
        second = customer_projects.save_project({"name": "第二个客户", "sender_name": "李经理"})
        self.assertNotEqual(first["id"], second["id"])
        self.assertFalse(second.get("account_id"))
        data_dir = customer_projects.data_dir(second["id"])
        self.assertTrue((data_dir / "leads.csv").exists())
        self.assertNotEqual(first["id"], data_dir.name)

        account = mail_accounts.save_account({
            "label": "另一个品牌", "provider": "aliyun", "sender_email": "other@example.com",
            "sender_name": "李经理", "app_password": "secret", "project_id": second["id"],
        })
        bound = customer_projects.save_project({"id": second["id"], "account_id": account["id"]})
        self.assertEqual(account["id"], bound["account_id"])
        # 账户归属项目，其他项目不能借用。
        with self.assertRaisesRegex(RuntimeError, "属于另一个客户项目"):
            customer_projects.save_project({
                "name": "错误绑定", "sender_name": "李经理", "account_id": account["id"],
            })

    def test_activate_switches_active_project_and_data_dir(self):
        first = customer_projects.active_project()
        second = customer_projects.save_project({"name": "第二客户", "sender_name": "王经理"})
        account = mail_accounts.save_account({
            "label": "第二个", "provider": "tencent", "sender_email": "two@example.com",
            "sender_name": "王经理", "app_password": "secret", "project_id": second["id"],
        })
        customer_projects.save_project({"id": second["id"], "account_id": account["id"]})
        customer_projects.activate_project(second["id"])
        self.assertEqual(second["id"], customer_projects.active_project_id())
        self.assertEqual(second["id"], customer_projects.active_data_dir().name)
        self.assertNotEqual(first["id"], customer_projects.active_project_id())

    def test_project_config_overrides_global_brand_fields(self):
        project = customer_projects.active_project()
        cfg = customer_projects.apply_to_config({
            "company_name": "GLOBAL", "signature": "GLOBAL", "your_city": "GLOBAL",
        }, project)
        self.assertEqual("Jianli Bicycle", cfg["company_name"])
        self.assertEqual("Best regards,\nMr. Yao", cfg["signature"])
        self.assertEqual("Hebei", cfg["your_city"])
        self.assertEqual(project["id"], cfg["project_id"])

    def test_rhythm_is_isolated_per_project(self):
        first = customer_projects.active_project()
        second = customer_projects.save_project({"name": "节奏独立项目"})
        customer_projects.save_project({
            "id": first["id"], "daily_limit": 12,
            "min_delay_seconds": 90, "max_delay_seconds": 240,
        })
        customer_projects.save_project({"id": second["id"], "daily_limit": 7})

        a = customer_projects.get_project(first["id"])
        b = customer_projects.get_project(second["id"])
        self.assertEqual(12, a["daily_limit"])
        self.assertEqual(7, b["daily_limit"])
        self.assertEqual(90, a["min_delay_seconds"])
        # 新项目使用自己的默认值，不受另一个项目影响。
        self.assertEqual(60, b["min_delay_seconds"])
        self.assertEqual(180, b["max_delay_seconds"])

        cfg_a = customer_projects.apply_to_config({"daily_limit": 99}, a)
        cfg_b = customer_projects.apply_to_config({"daily_limit": 99}, b)
        self.assertEqual(12, cfg_a["daily_limit"])
        self.assertEqual(7, cfg_b["daily_limit"])


if __name__ == "__main__":
    unittest.main()
