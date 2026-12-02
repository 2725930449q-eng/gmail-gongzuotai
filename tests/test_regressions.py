import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import openpyxl

OUTREACH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OUTREACH))

import app
import collect
import gmail_api
import mail_accounts
import send_cold_email as core
import send_snapshots
import ai_writer
import sender
import service_guard
import store


def write_xlsx(path, headers, rows):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(row)
    wb.save(path)
    wb.close()


class CollectRegressionTests(unittest.TestCase):
    def test_dedupe_preserves_blank_rows_and_source_positions(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "raw.xlsx"
            write_xlsx(src, ["采购商原始", "采购商本地名", "产品"], [
                ["", "", "blank-product"],
                ["ACME INC", "", "bike"],
                ["ACME INC", "", "parts"],
            ])
            result = collect.dedupe_files([src], root=root, name="result")
            self.assertEqual(3, result["total_rows"])
            self.assertEqual(1, result["companies"])
            self.assertEqual(1, result["blank_rows"])
            self.assertEqual(2, result["output_rows"])
            self.assertEqual(1, result["merged"])
            wb = openpyxl.load_workbook(result["dst"], data_only=True)
            ws = wb.active
            headers = [c.value for c in ws[1]]
            rows = list(ws.iter_rows(min_row=2, values_only=True))
            self.assertIn("来源位置", headers)
            self.assertEqual(2, len(rows))
            positions = [r[headers.index("来源位置")] for r in rows]
            self.assertTrue(any("raw.xlsx#2" in str(p) for p in positions))
            self.assertTrue(any("raw.xlsx#3" in str(p) and "raw.xlsx#4" in str(p) for p in positions))
            wb.close()

    def test_extract_names_is_unlimited_and_returns_excel_rows(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "source.xlsx"
            write_xlsx(src, ["采购商原始"], [["A"], ["B"], ["C"]])
            result = collect.extract_names(src)
            self.assertEqual(3, result["count"])
            self.assertEqual([2, 3, 4], [x["row"] for x in result["items"]])
            self.assertEqual(["A", "B", "C"], result["names"])

    def test_merge_updates_existing_collection_columns(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "source.xlsx"
            write_xlsx(src, ["采购商原始", "采集状态", "邮箱", "网址"], [[
                "ACME", "旧状态", "old@example.com", "https://old.example"
            ]])
            records = [{"采购商名称": "ACME", "采集状态": "成功", "邮箱": "new@example.com", "网址": ""}]
            result = collect.merge_result(src, records, root=root, name="merged")
            self.assertEqual(1, result["matched"])
            self.assertTrue(result["file_email"])
            wb = openpyxl.load_workbook(result["file_email"], data_only=True)
            ws = wb.active
            headers = [c.value for c in ws[1]]
            row = next(ws.iter_rows(min_row=2, values_only=True))
            self.assertEqual("成功", row[headers.index("采集状态")])
            self.assertEqual("new@example.com", row[headers.index("邮箱")])
            self.assertFalse(row[headers.index("网址")])
            wb.close()

    def test_completed_task_auto_classifies_and_is_idempotent(self):
        import json

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "source.xlsx"
            write_xlsx(src, ["采购商原始"], [["EMAIL"], ["WEB"], ["EMPTY"], ["FAILED"]])
            task = {"id": "t_done", "status": "completed", "source": str(src)}
            legacy = {"id": "t_legacy", "status": "completed", "source": ""}
            records = [
                {"采购商名称": "EMAIL", "采集状态": "成功", "邮箱": "a@example.com", "网址": ""},
                {"采购商名称": "WEB", "采集状态": "成功", "邮箱": "", "网址": "https://example.com"},
                {"采购商名称": "EMPTY", "采集状态": "成功", "邮箱": "--", "网址": "-"},
                {"采购商名称": "FAILED", "采集状态": "搜索超时", "邮箱": "", "网址": ""},
            ]

            def fake_open(url, timeout):
                payload = {"tasks": [task, legacy]} if url.endswith("/api/tasks") else {"results": records}
                response = MagicMock()
                response.read.return_value = json.dumps(payload).encode("utf-8")
                response.__enter__.return_value = response
                return response

            with patch.object(collect, "CLASSIFY_PATH", root / "classification.json"), \
                 patch("urllib.request.urlopen", side_effect=fake_open) as opened:
                result = collect.sync_completed_tasks(root=root)
                self.assertTrue(result["ok"])
                self.assertEqual(1, len(result["skipped"]))
                self.assertEqual(1, result["processed"][0]["tier_email"])
                self.assertEqual(1, result["processed"][0]["tier_web"])
                self.assertEqual(2, result["processed"][0]["dropped"])
                self.assertTrue(Path(result["processed"][0]["file_email"]).exists())
                self.assertTrue(Path(result["processed"][0]["file_web"]).exists())
                self.assertIn("t_done", result["processed"][0]["file_email"])

                again = collect.sync_completed_tasks(root=root)
                self.assertEqual([], again["processed"])
                # 第二次只检查任务列表，不再下载结果或重写分类文件。
                self.assertEqual(3, opened.call_count)
                self.assertTrue(opened.call_args.args[0].endswith("/api/tasks"))


class ServiceStartupRegressionTests(unittest.TestCase):
    def test_existing_tcloud_service_is_not_started_twice(self):
        with patch.object(app, "_port_listening", return_value=True), \
             patch.object(app.subprocess, "Popen") as popen:
            result = app.ensure_tcloud_service()
        self.assertEqual({"ok": True, "started": False}, result)
        popen.assert_not_called()

    def test_tcloud_service_starts_when_port_is_down(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "outreach"
            service = Path(td) / "_leadgen" / "tcloud-collect"
            (service / "src").mkdir(parents=True)
            (service / "src" / "server.mjs").write_text("// test", encoding="utf-8")
            process = Mock(pid=1234)
            process.poll.return_value = None
            with patch.object(app, "BASE", base), \
                 patch.object(app, "_port_listening", side_effect=[False, True]), \
                 patch.object(app.subprocess, "Popen", return_value=process) as popen, \
                 patch.dict(app.os.environ, {}, clear=False):
                app.os.environ.pop("PORT", None)
                result = app.ensure_tcloud_service()
            self.assertTrue(result["ok"])
            self.assertTrue(result["started"])
            self.assertEqual(1234, result["pid"])
            self.assertEqual(1, popen.call_count)


class ServiceGuardRegressionTests(unittest.TestCase):
    def test_guard_does_not_restart_healthy_services(self):
        with patch.object(service_guard, "healthy", return_value="ok"), \
             patch.object(service_guard, "start_tcloud") as tcloud, \
             patch.object(service_guard, "start_app") as workbench:
            result = service_guard.ensure_once()
        self.assertTrue(result["ok"])
        tcloud.assert_not_called()
        workbench.assert_not_called()

    def test_guard_never_touches_unknown_port_owner(self):
        with patch.object(service_guard, "healthy", return_value="conflict"), \
             patch.object(service_guard, "start_tcloud") as tcloud, \
             patch.object(service_guard, "start_app") as workbench:
            result = service_guard.ensure_once()
        self.assertFalse(result["ok"])
        self.assertEqual("port_conflict", result["services"]["tcloud"]["action"])
        self.assertEqual("port_conflict", result["services"]["workbench"]["action"])
        tcloud.assert_not_called()
        workbench.assert_not_called()

    def test_portable_node_runtime_has_priority(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            node = root / "runtime" / "node" / "node.exe"
            node.parent.mkdir(parents=True)
            node.write_bytes(b"stub")
            with patch.object(service_guard, "ROOT", root), \
                 patch.dict(service_guard.os.environ, {}, clear=False):
                service_guard.os.environ.pop("TCLOUD_NODE", None)
                self.assertEqual(str(node), service_guard.find_node())


class LogRegressionTests(unittest.TestCase):
    def test_old_log_schema_is_upgraded_and_history_is_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sent_log.csv"
            path.write_text(
                "timestamp,email,company,status,error\n"
                "2026-01-01 00:00:00,old@example.com,OLD,sent,\n",
                encoding="utf-8")
            with patch.object(core, "LOG_PATH", path):
                core.append_log("new@example.com", "NEW", "sent", "", account={
                    "id": "A1", "label": "阿里销售", "sender_email": "sales@example.com",
                })
                rows = core.load_log()
            self.assertEqual(2, len(rows))
            self.assertEqual("old@example.com", rows[0]["email"])
            self.assertEqual("", rows[0].get("account_label", ""))
            self.assertEqual("阿里销售", rows[1]["account_label"])
            self.assertEqual("sales@example.com", rows[1]["sender_email"])
            self.assertIn("account_id", path.read_text(encoding="utf-8").splitlines()[0])


class StoreRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.paths = {
            "LEADS_PATH": root / "leads.csv",
            "STATE_PATH": root / "state.json",
            "BATCHES_PATH": root / "batches.json",
            "TEMPLATES_PATH": root / "templates.json",
            "CONFIG_PATH": root / "config.json",
        }
        self.patchers = [patch.object(store, key, value) for key, value in self.paths.items()]
        for p in self.patchers:
            p.start()
        store.save_leads([])

    def tearDown(self):
        for p in self.patchers:
            p.stop()
        self.tmp.cleanup()

    def test_merge_collected_preserves_product_and_order_fields(self):
        result = store.merge_collected([{
            "采集状态": "成功", "匹配企业": "ACME", "邮箱": "a@example.com",
            "国家地区": "美国", "产品": "自行车", "订单金额": "1200", "订单数": "3",
        }])
        self.assertEqual(1, result["added"])
        lead = store.load_leads()[0]
        self.assertEqual("自行车", lead["product"])
        self.assertEqual("1200", lead["order_amount"])
        self.assertEqual("3", lead["order_count"])

    def test_failed_lead_can_be_retried(self):
        store.save_leads([{"id": "L0001", "company": "ACME", "email": "a@example.com"}])
        store.set_status("L0001", "failed", error="temporary")
        self.assertEqual(1, store.retry_failed(["L0001"]))
        self.assertEqual("queued", store.status_of(store.load_state(), "L0001"))

    def test_batch_records_sender_account_without_touching_other_fields(self):
        bid = store.new_batch(10, account_id="A1", account_label="阿里销售",
                              sender_email="sales@example.com")
        batch = store.list_batches()[0]
        self.assertEqual(bid, batch["id"])
        self.assertEqual("A1", batch["account_id"])
        self.assertEqual("阿里销售", batch["account_label"])
        self.assertEqual(0, batch["ok"])


class SenderRegressionTests(unittest.TestCase):
    def setUp(self):
        sender.STATE["running"] = False
        self.cfg = {
            "send_channel": "smtp", "app_password": "test", "sender_email": "sender@example.com",
            "daily_limit": 25, "dedupe_by_company": True,
        }

    def test_invalid_queued_email_never_enters_batch(self):
        items = [{"id": "L1", "company": "Bad", "email": "not-an-email", "status": "queued"}]
        with patch.object(store, "enabled_templates", return_value=[{"id": "T1", "body": "Hi"}]), \
             patch.object(store, "leads_with_meta", return_value=items), \
             patch.object(store, "set_status"), \
             patch.object(core, "load_log", return_value=[]), \
             patch.object(core, "sent_today", return_value=0):
            with self.assertRaisesRegex(RuntimeError, "没有可发送"):
                sender.start(self.cfg)

    def test_historically_sent_company_is_suppressed(self):
        items = [{"id": "L1", "company": "ACME Inc", "email": "new@example.com", "status": "queued"}]
        logs = [{"email": "old@example.com", "company": "ACME", "status": "sent", "timestamp": "2026-01-01 00:00:00"}]
        with patch.object(store, "enabled_templates", return_value=[{"id": "T1", "body": "Hi"}]), \
             patch.object(store, "leads_with_meta", return_value=items), \
             patch.object(core, "load_log", return_value=logs), \
             patch.object(core, "sent_today", return_value=0):
            with self.assertRaisesRegex(RuntimeError, "没有可发送"):
                sender.start(self.cfg)

    def test_unsubscribe_is_always_appended(self):
        subject, body = sender.render_with(
            {"id": "T1", "subject": "Hello", "body": "Hello {company}"},
            {"company": "ACME"}, {"unsubscribe_line": ""})
        self.assertEqual("Hello", subject)
        self.assertIn("unsubscribe", body.lower())

    def test_gmail_refreshes_token_and_retries_one_401(self):
        cfg = {"gmail_api": {"access_token": "old", "expires_at": 9999999999}}
        with patch.object(gmail_api, "ensure_access_token", side_effect=[("new", {}), ("fresh", {})]) as ensure, \
             patch.object(gmail_api, "send_raw", side_effect=[(False, "HTTP 401: expired"), (True, "gmail-id")]) as send, \
             patch.object(store, "patch_config"):
            good, info = sender._send_gmail(cfg, b"raw", None)
        self.assertTrue(good)
        self.assertEqual("gmail-id", info)
        self.assertEqual(2, ensure.call_count)
        self.assertEqual(2, send.call_count)

    def test_gmail_token_is_persisted_to_the_selected_account(self):
        cfg = {"account_id": "A1", "gmail_api": {"refresh_token": "rt"}}
        with patch.object(gmail_api, "ensure_access_token", return_value=("token", {"expires_at": 1})), \
             patch.object(mail_accounts, "update_gmail_state") as update, \
             patch.object(store, "patch_config") as legacy:
            self.assertEqual("token", sender._gmail_access_token(cfg, None))
        update.assert_called_once_with("A1", updates={"expires_at": 1})
        legacy.assert_not_called()

    def test_preview_mode_blocks_all_real_sending(self):
        sender.STATE["running"] = False
        sender.set_send_allowed(False)
        try:
            with self.assertRaisesRegex(RuntimeError, "预览版"):
                sender.start(self.cfg)
        finally:
            sender.set_send_allowed(True)

    def test_running_batch_blocks_account_switch(self):
        sender.STATE["running"] = True
        try:
            with patch.object(mail_accounts, "activate_account") as activate:
                with self.assertRaisesRegex(RuntimeError, "正在发送中"):
                    sender.activate_account("A2")
                activate.assert_not_called()
        finally:
            sender.STATE["running"] = False

    def test_send_run_records_account_on_lead_and_log(self):
        smtp = Mock()
        smtp.send_message = Mock()
        cfg = dict(self.cfg)
        cfg.update({
            "account_id": "A1", "account_label": "阿里销售",
            "account_provider": "aliyun", "sender_email": "sales@example.com",
            "smtp_host": "smtp.qiye.aliyun.com", "proxy": {"enabled": False},
        })
        lead = {"id": "L1", "company": "ACME", "email": "buyer@example.com"}
        snap_dir = tempfile.TemporaryDirectory()
        snap_path = Path(snap_dir.name) / "send_snapshots.jsonl"
        with patch.object(store, "enabled_templates", return_value=[{"id": "T1", "body": "Hi"}]), \
             patch.object(store, "pick_template", return_value={"id": "T1", "name": "模板 A", "body": "Hi"}), \
             patch.object(store, "set_status") as set_status, \
             patch.object(store, "update_batch"), \
             patch.object(core, "make_smtp", return_value=smtp), \
             patch.object(core, "append_log") as append_log, \
             patch.object(send_snapshots, "SNAPSHOT_PATH", snap_path):
            sender._run(cfg, [lead], "B1", 0)
            snap = send_snapshots.get("B1", "L1")
        self.assertEqual(1, smtp.send_message.call_count)
        final = set_status.call_args_list[-1]
        self.assertEqual("A1", final.kwargs["account_id"])
        self.assertEqual("阿里销售", final.kwargs["account_label"])
        self.assertEqual("sales@example.com", final.kwargs["sender_email"])
        self.assertEqual("阿里销售", append_log.call_args.kwargs["account"]["label"])
        self.assertIn("sales@example.com", str(smtp.send_message.call_args.args[0]["From"]))

        snap = snap if snap is not None else send_snapshots.get("B1", "L1")
        self.assertIsNotNone(snap)
        self.assertEqual("buyer@example.com", snap["email"])
        self.assertIn("Hi", snap["body"])
        self.assertEqual("sent", snap["status"])
        snap_dir.cleanup()

    def test_ai_generation_used_and_fatal_stops_batch(self):
        smtp = Mock()
        smtp.send_message = Mock()
        cfg = dict(self.cfg)
        cfg.update({
            "sender_email": "sales@example.com", "smtp_host": "smtp.example.com",
            "proxy": {"enabled": False}, "ai_enabled": True, "ai_model": "deepseek-flash",
        })
        lead = {"id": "L1", "company": "ACME", "email": "buyer@example.com"}
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "send_snapshots.jsonl"
            with patch.object(store, "enabled_templates", return_value=[{"id": "T1", "body": "Hi"}]), \
                 patch.object(store, "pick_template", return_value={"id": "T1", "name": "模板 A", "body": "Hi"}), \
                 patch.object(store, "set_status"), \
                 patch.object(store, "update_batch"), \
                 patch.object(core, "make_smtp", return_value=smtp), \
                 patch.object(core, "append_log"), \
                 patch.object(send_snapshots, "SNAPSHOT_PATH", snap_path):
                with patch.object(ai_writer, "compose", return_value={
                        "ok": True, "subject": "AI subject", "body": "AI body text.",
                        "similarity": 0.12}):
                    sender._run(cfg, [lead], "B1", 0)
                ok_snap = send_snapshots.get("B1", "L1")
                ok_msg = smtp.send_message.call_args.args[0]

                calls_before = smtp.send_message.call_count
                with patch.object(ai_writer, "compose", return_value={
                        "ok": False, "fatal": "auth", "error": "鉴权失败（HTTP 401）"}):
                    sender._run(cfg, [lead], "B2", 0)
                self.assertEqual(calls_before, smtp.send_message.call_count)
                self.assertEqual("error", sender.STATE["phase"])
                self.assertIn("AI 生成无法继续", sender.STATE.get("error") or "")

        self.assertTrue(ok_snap["ai_used"])
        self.assertIn("AI body text", ok_snap["body"])
        self.assertIn("AI subject", str(ok_msg["Subject"]))

    def test_ai_best_effort_recorded(self):
        smtp = Mock()
        smtp.send_message = Mock()
        cfg = dict(self.cfg)
        cfg.update({
            "sender_email": "sales@example.com", "smtp_host": "smtp.example.com",
            "proxy": {"enabled": False}, "ai_enabled": True, "ai_model": "deepseek-flash",
        })
        lead = {"id": "L1", "company": "ACME", "email": "buyer@example.com"}
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "send_snapshots.jsonl"
            with patch.object(store, "enabled_templates", return_value=[{"id": "T1", "body": "Hi"}]), \
                 patch.object(store, "pick_template", return_value={"id": "T1", "name": "模板 A", "body": "Hi"}), \
                 patch.object(store, "set_status"), \
                 patch.object(store, "update_batch"), \
                 patch.object(core, "make_smtp", return_value=smtp), \
                 patch.object(core, "append_log"), \
                 patch.object(send_snapshots, "SNAPSHOT_PATH", snap_path):
                with patch.object(ai_writer, "compose", return_value={
                        "ok": True, "subject": "AI best", "body": "AI body text.",
                        "similarity": 0.55, "best_effort": True,
                        "note": "经 3 轮修正后取相似度最低的版本"}):
                    sender._run(cfg, [lead], "B3", 0)
                snap = send_snapshots.get("B3", "L1")

        self.assertIsNotNone(snap)
        self.assertTrue(snap["ai_used"])
        self.assertIn("AI body text", snap["body"])


if __name__ == "__main__":
    unittest.main()
