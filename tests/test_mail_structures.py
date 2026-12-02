#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""邮件结构库：内置框架、增删改、激活切换与回退。"""

import sys
import tempfile
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import mail_structures


class MailStructuresTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "projects" / "P1"
        self.dir.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_builtins_seeded_once_with_active_first(self):
        self.assertTrue(mail_structures.ensure_builtins(self.dir))
        state = mail_structures.public_state(self.dir)
        self.assertEqual(5, len(state["items"]))
        self.assertEqual("通用骨架", state["active_name"])
        self.assertFalse(mail_structures.ensure_builtins(self.dir))
        self.assertEqual(5, len(mail_structures.public_state(self.dir)["items"]))

    def test_save_new_and_edit(self):
        item = mail_structures.save_item(self.dir, {
            "name": "我的爆款", "description": "实测回复率高",
            "structure": "1. 开场：…\n2. 行动：…"})
        state = mail_structures.public_state(self.dir)
        self.assertEqual(6, len(state["items"]))
        edited = mail_structures.save_item(self.dir, {
            "id": item["id"], "name": "爆款V2", "structure": "只写两段"})
        self.assertEqual("爆款V2", edited["name"])
        self.assertEqual(6, len(mail_structures.items(self.dir)))

    def test_save_validates_required_fields(self):
        with self.assertRaisesRegex(RuntimeError, "名称"):
            mail_structures.save_item(self.dir, {"name": "", "structure": "x"})
        with self.assertRaisesRegex(RuntimeError, "结构内容"):
            mail_structures.save_item(self.dir, {"name": "x", "structure": ""})

    def test_activate_switches_current(self):
        state = mail_structures.public_state(self.dir)
        target = state["items"][2]
        active = mail_structures.activate(self.dir, target["id"])
        self.assertEqual(target["id"], active["id"])
        self.assertEqual(target["name"],
                         mail_structures.public_state(self.dir)["active_name"])

    def test_delete_falls_back_and_protects_last(self):
        state = mail_structures.public_state(self.dir)
        first, second = state["items"][0], state["items"][1]
        mail_structures.activate(self.dir, second["id"])
        new_active = mail_structures.delete_item(self.dir, second["id"])
        self.assertEqual(first["id"], new_active)
        self.assertEqual(4, len(mail_structures.items(self.dir)))
        with self.assertRaisesRegex(RuntimeError, "至少保留一套"):
            for item in list(mail_structures.items(self.dir))[:-1]:
                mail_structures.delete_item(self.dir, item["id"])
            mail_structures.delete_item(self.dir, mail_structures.items(self.dir)[0]["id"])
        self.assertEqual(1, len(mail_structures.items(self.dir)))

    def test_delete_missing_raises(self):
        with self.assertRaisesRegex(RuntimeError, "不存在"):
            mail_structures.delete_item(self.dir, "NOPE")
        with self.assertRaisesRegex(RuntimeError, "不存在"):
            mail_structures.activate(self.dir, "NOPE")


if __name__ == "__main__":
    unittest.main()
