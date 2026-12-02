import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

OUTREACH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OUTREACH))

import app
import mail_accounts


class MailAccountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = {
            "ACCOUNTS_PATH": root / "mail_accounts.json",
            "LEGACY_CONFIG_PATH": root / "config.json",
        }
        self.patchers = [patch.object(mail_accounts, key, value) for key, value in self.paths.items()]
        for item in self.patchers:
            item.start()

    def tearDown(self):
        for item in self.patchers:
            item.stop()
        self.tmp.cleanup()

    def write_legacy(self, cfg):
        self.paths["LEGACY_CONFIG_PATH"].write_text(json.dumps(cfg), encoding="utf-8")

    def add_smtp(self, provider="aliyun", email="sales@example.com", label="销售邮箱", project_id="P_TEST"):
        return mail_accounts.save_account({
            "label": label,
            "provider": provider,
            "sender_email": email,
            "sender_name": "Sales",
            "app_password": "client-secret",
            "project_id": project_id,
        })

    def test_legacy_gmail_is_migrated_without_losing_credentials(self):
        legacy = {
            "sender_email": "person@gmail.com",
            "sender_name": "Alex",
            "send_channel": "gmail_api",
            "app_password": "legacy-password",
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 465,
            "gmail_api": {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt"},
        }
        self.write_legacy(legacy)
        account = mail_accounts.active_account()
        self.assertEqual("gmail", account["provider"])
        self.assertEqual("gmail_api", account["send_channel"])
        self.assertEqual("legacy-password", account["app_password"])
        self.assertEqual("rt", account["gmail_api"]["refresh_token"])
        self.assertEqual(account["id"], mail_accounts.active_account_id())
        # 迁移只新增账户文件，不改旧配置。
        self.assertEqual(legacy, json.loads(self.paths["LEGACY_CONFIG_PATH"].read_text(encoding="utf-8")))

    def test_public_state_never_exposes_secrets(self):
        self.write_legacy({
            "sender_email": "person@gmail.com",
            "gmail_api": {"client_id": "cid", "client_secret": "very-secret", "refresh_token": "refresh"},
            "app_password": "password",
        })
        state = mail_accounts.public_state()
        rendered = json.dumps(state)
        self.assertNotIn("very-secret", rendered)
        self.assertNotIn("refresh", rendered)
        self.assertNotIn("password", rendered.replace("password_set", ""))
        self.assertTrue(state["accounts"][0]["password_set"])
        self.assertTrue(state["accounts"][0]["gmail"]["authorized"])

    def test_multiple_providers_can_be_saved_and_switched(self):
        ali = self.add_smtp("aliyun", "ali@example.com", "阿里销售")
        tx = self.add_smtp("tencent", "tx@example.com", "腾讯销售")
        self.assertEqual("smtp.qiye.aliyun.com", ali["smtp_host"])
        self.assertEqual("smtp.exmail.qq.com", tx["smtp_host"])
        self.assertEqual(465, tx["smtp_port"])
        self.assertFalse(tx["use_proxy"])
        mail_accounts.activate_account(tx["id"])
        self.assertEqual(tx["id"], mail_accounts.active_account_id())
        self.assertEqual(2, len(mail_accounts.list_accounts()))

    def test_blank_password_and_secret_preserve_existing_values(self):
        account = self.add_smtp()
        updated = mail_accounts.save_account({"id": account["id"], "label": "新备注", "app_password": ""})
        self.assertEqual("client-secret", updated["app_password"])
        self.assertEqual("新备注", updated["label"])

    def test_changing_gmail_address_requires_reauthorization(self):
        self.write_legacy({
            "sender_email": "old@gmail.com", "send_channel": "gmail_api",
            "gmail_api": {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt"},
        })
        account = mail_accounts.active_account()
        updated = mail_accounts.save_account({"id": account["id"], "sender_email": "new@gmail.com"})
        self.assertEqual("", updated["gmail_api"]["refresh_token"])
        self.assertEqual("cs", updated["gmail_api"]["client_secret"])

    def test_send_config_uses_account_snapshot_and_direct_enterprise_smtp(self):
        ali = self.add_smtp()
        cfg = mail_accounts.resolve_send_config({
            "sender_email": "legacy@gmail.com", "daily_limit": 25,
            "proxy": {"enabled": True, "host": "127.0.0.1", "port": 7890},
        })
        self.assertEqual(ali["id"], cfg["account_id"])
        self.assertEqual(ali["sender_email"], cfg["sender_email"])
        self.assertEqual("client-secret", cfg["app_password"])
        self.assertFalse(cfg["proxy"]["enabled"])
        self.assertEqual(25, cfg["daily_limit"])

    def test_gmail_token_updates_do_not_touch_other_accounts(self):
        self.write_legacy({"sender_email": "person@gmail.com", "gmail_api": {"refresh_token": "old"}})
        gmail = mail_accounts.active_account()
        ali = self.add_smtp()
        mail_accounts.update_gmail_state(gmail["id"], {"access_token": "new", "expires_at": 123})
        self.assertEqual("new", mail_accounts.get_account(gmail["id"])["gmail_api"]["access_token"])
        self.assertNotIn("access_token", mail_accounts.get_account(ali["id"]).get("gmail_api", {}))

    def test_gmail_oauth_state_is_bound_to_selected_account(self):
        self.write_legacy({
            "sender_email": "person@gmail.com",
            "gmail_api": {"client_id": "cid", "client_secret": "secret"},
        })
        gmail = mail_accounts.active_account()
        state = mail_accounts.begin_gmail_oauth(gmail["id"])
        self.assertTrue(state.startswith(gmail["id"] + "."))
        self.assertEqual(state, mail_accounts.get_account(gmail["id"])["oauth_state"])
        self.assertNotIn("oauth_state", json.dumps(mail_accounts.public_state()))

    def test_delete_active_account_selects_remaining_account(self):
        ali = self.add_smtp("aliyun", "ali@example.com")
        tx = self.add_smtp("tencent", "tx@example.com")
        mail_accounts.activate_account(ali["id"])
        active = mail_accounts.delete_account(ali["id"])
        self.assertEqual(tx["id"], active)
        self.assertEqual(1, len(mail_accounts.list_accounts()))

    def test_invalid_provider_and_email_are_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "服务商"):
            self.add_smtp("unknown")
        with self.assertRaisesRegex(RuntimeError, "邮箱地址"):
            self.add_smtp("aliyun", "not-an-email")

    def test_public_config_exposes_active_account_but_never_credentials(self):
        self.write_legacy({
            "sender_email": "person@gmail.com", "send_channel": "gmail_api",
            "gmail_api": {"client_id": "cid", "client_secret": "secret", "refresh_token": "token"},
            "app_password": "password",
        })
        view = app.public_config({"daily_limit": 25})
        rendered = json.dumps(view)
        self.assertNotIn('"secret"', rendered)
        self.assertNotIn('"token"', rendered)
        self.assertNotIn('"password"', rendered)
        self.assertEqual("person@gmail.com", view["sender_email"])
        self.assertEqual("gmail_api", view["send_channel"])
        self.assertEqual(1, len(view["accounts"]["accounts"]))


if __name__ == "__main__":
    unittest.main()
