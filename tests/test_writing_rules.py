#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""写作约束模块：全局默认、项目覆盖、合并与禁用词提取。"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import writing_rules
import ai_writer


class WritingRulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.patcher = patch.object(writing_rules, "RULES_PATH",
                                    self.root / "writing_rules.json")
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_first_load_seeds_practical_defaults(self):
        glob = writing_rules.global_rules()
        self.assertIn("开场", glob["structure"])
        self.assertIn("事实", glob["rules"])
        self.assertIn("不要", glob["avoid"])

    def test_project_inherits_and_appends_by_default(self):
        writing_rules.save_project("P1", {"structure": "项目补充结构"})
        brief = writing_rules.effective_brief({"id": "P1"})
        self.assertIn("开场", brief["structure"])
        self.assertIn("项目补充结构", brief["structure"])
        self.assertIn("不要编造客户案例", brief["avoid"])

    def test_project_override_ignores_global(self):
        writing_rules.save_project("P1", {"mode": "override",
                                          "structure": "只用项目结构",
                                          "rules": "只用项目规则",
                                          "avoid": "只用项目禁止项"})
        brief = writing_rules.effective_brief({"id": "P1"})
        self.assertEqual("只用项目结构", brief["structure"])
        self.assertEqual("只用项目规则", brief["rules"])
        self.assertNotIn("开场", brief["structure"])
        empty = writing_rules.effective_brief({"id": "P2"})
        self.assertTrue(empty["structure"])

    def test_forbidden_phrases_only_short_actionable_words(self):
        brief = {"avoid": "- 不要编造客户案例\n最低价\n100% 保证\n"
                          "不要承诺交期或独家代理"}
        phrases = writing_rules.forbidden_phrases(brief)
        self.assertEqual(["最低价", "100% 保证"], phrases)

    def test_forget_project_cleans_rules(self):
        writing_rules.save_project("P1", {"rules": "x"})
        self.assertTrue(writing_rules.forget_project("P1"))
        self.assertEqual("", writing_rules.project_rules("P1")["rules"])
        self.assertFalse(writing_rules.forget_project("P1"))

    def test_ai_quality_check_blocks_forbidden_phrase(self):
        brief = {"avoid": "最低价"}
        cfg = {"project_language": "English"}
        result = ai_writer.quality_check(
            "Subject", "We offer the 最低价 for bicycle parts.", cfg, brief=brief)
        self.assertFalse(result["ok"])
        self.assertTrue(any("禁止内容" in x for x in result["issues"]))
        clean_body = ("Dear Purchasing Manager, we manufacture bicycle parts for "
                      "importers across Europe. Our factory supports certified "
                      "production lines, stable supply capacity and flexible packing "
                      "for your market. Please reply with your product range so we "
                      "can send a matching catalogue and quotation for your next "
                      "order cycle.")
        clean = ai_writer.quality_check("Subject", clean_body, cfg, brief=brief)
        self.assertTrue(clean["ok"], clean.get("issues"))


if __name__ == "__main__":
    unittest.main()
