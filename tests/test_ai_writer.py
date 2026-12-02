import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

OUTREACH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OUTREACH))

import ai_writer

CFG = {
    "company_name": "Jianli Bicycle",
    "industry": "自行车制造",
    "products": "山地车、儿童车",
    "advantages": "支持 OEM",
    "certifications": "CE、ISO 9001",
    "project_language": "English",
    "sender_name": "Mr. Yao",
    "unsubscribe_line": "Reply unsubscribe and I'll remove you.",
}


class AiWriterTests(unittest.TestCase):
    """AI 配置脱敏、生成解析、事实约束与质检。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ai_config.json"
        self.patcher = patch.object(ai_writer, "CONFIG_PATH", self.path)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_config_never_returns_api_key(self):
        ai_writer.save_config({"api_key": "sk-secret-123", "model": "deepseek-flash"})
        public = ai_writer.public_config()
        self.assertTrue(public["key_set"])
        self.assertNotIn("api_key", public)
        self.assertNotIn("sk-secret-123", json.dumps(public))
        self.assertEqual("sk-secret-123", ai_writer.load_config()["api_key"])

    def test_blank_key_keeps_existing(self):
        ai_writer.save_config({"api_key": "sk-1"})
        ai_writer.save_config({"model": "deepseek-flash", "api_key": ""})
        self.assertEqual("sk-1", ai_writer.load_config()["api_key"])

    def test_compose_returns_generated_mail(self):
        content = json.dumps({
            "subject": "Bicycle parts for your range",
            "body": ("Dear Purchasing Manager,\n\n"
                     "We manufacture mountain bikes and kids bikes with CE and ISO 9001 "
                     "for importers across Europe. Our factory supports OEM frames, custom "
                     "colors and stable delivery for seasonal programs, and we can quote "
                     "against your current specification.\n\n"
                     "Reply unsubscribe if not interested."),
        })
        with patch.object(ai_writer, "_chat", return_value=(True, content, None)):
            result = ai_writer.compose(CFG, {"company": "ACME", "email": "a@example.com"},
                                       None, {"api_key": "k"})
        self.assertTrue(result["ok"])
        self.assertIn("CE", result["body"])

    def test_compose_feedback_rewrite_passes(self):
        bad = json.dumps({"subject": "Hi", "body": "We are FDA approved and cheap. Reply unsubscribe."})
        good = json.dumps({"subject": "Hi",
                           "body": "We make bicycles with CE and ISO 9001 certification. Reply unsubscribe."})
        with patch.object(ai_writer, "_chat",
                          side_effect=[(True, bad, None), (True, good, None)]):
            result = ai_writer.compose(CFG, {"company": "ACME"}, None, {"api_key": "k"})
        self.assertTrue(result["ok"])
        self.assertFalse(result.get("best_effort"))

    def test_compose_returns_best_effort_when_rewrites_exhausted(self):
        bad = json.dumps({"subject": "Hi", "body": "We are FDA approved and cheap. Reply unsubscribe."})
        with patch.object(ai_writer, "_chat", return_value=(True, bad, None)):
            result = ai_writer.compose(CFG, {"company": "ACME"}, None, {"api_key": "k"})
        self.assertTrue(result["ok"])
        self.assertTrue(result.get("best_effort"))

    def test_compose_reports_fatal_on_auth_error(self):
        with patch.object(ai_writer, "_chat",
                          return_value=(False, "鉴权失败（HTTP 401）", "auth")):
            result = ai_writer.compose(CFG, {"company": "ACME"}, None, {"api_key": "k"})
        self.assertFalse(result["ok"])
        self.assertEqual("auth", result.get("fatal"))

    def test_quality_rejects_leftover_placeholder(self):
        result = ai_writer.quality_check(
            "Hello {company}",
            "Dear {first_name}, we make bicycles for importers.\n\nReply unsubscribe.",
            CFG)
        self.assertFalse(result["ok"])
        self.assertTrue(any("占位符" in x for x in result["issues"]))

    def test_quality_rejects_repetition(self):
        body = ("We make bicycles for importers in Europe with reliable delivery "
                "and OEM support for your own brand.")
        result = ai_writer.quality_check("Hi", body, CFG, recent_bodies=[body])
        self.assertFalse(result["ok"])
        self.assertTrue(any("相似" in x for x in result["issues"]))

    def test_invalid_json_is_rejected(self):
        with patch.object(ai_writer, "_chat", return_value=(True, "not json", None)):
            result = ai_writer.compose(CFG, {"company": "ACME"}, None, {"api_key": "k"})
        self.assertFalse(result["ok"])
        self.assertIn("JSON", result["error"])

    def test_test_connection_reports_failure(self):
        with patch.object(ai_writer, "_chat", return_value=(False, "HTTP 401", "auth")):
            result = ai_writer.test_connection({"api_key": "k"})
        self.assertFalse(result["ok"])
        self.assertIn("401", result["error"])


if __name__ == "__main__":
    unittest.main()
