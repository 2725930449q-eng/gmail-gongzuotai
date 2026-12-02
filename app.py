#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
邮件外发任务台 —— 本地服务

    python app.py                 启动并打开浏览器
    python app.py --port 8765
    python app.py --no-browser

只监听 127.0.0.1，不对外网开放。
"""

import argparse
import base64
import csv
import hmac
import json
import os
import smtplib
import socket
import ssl
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, parse_qs

BASE = Path(__file__).parent
sys.path.insert(0, str(BASE))

import parsers
import collect
import customer_projects
import gmail_api
import mail_accounts
import send_cold_email as core
import send_snapshots
import ai_writer
import mail_structures
import writing_rules
import sender
import store

WEB_DIR = BASE / "web"
CONFIG_PATH = store.CONFIG_PATH


def preview_mode():
    if os.environ.get("OUTREACH_PREVIEW") == "1":
        return True
    try:
        info = json.loads((BASE / "VERSION.json").read_text(encoding="utf-8"))
        return info.get("channel") == "preview" and not info.get("real_sending_enabled", False)
    except Exception:
        return False


# ---------------- 配置 ----------------

DEFAULT_RHYTHM = {
    "daily_limit": 25,
    "min_delay_seconds": 90,
    "max_delay_seconds": 300,
    "delay_sigma": 0.45,
    "rest_every": 8,
    "rest_min_seconds": 480,
    "rest_max_seconds": 1200,
    "rest_probability": 0.85,
    "dedupe_by_company": True,
    "send_window": {"enabled": True, "start": "09:00", "end": "18:00", "weekdays_only": True},
}


def read_config():
    if not CONFIG_PATH.exists():
        return dict(DEFAULT_RHYTHM)
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return dict(DEFAULT_RHYTHM)
    for k, v in DEFAULT_RHYTHM.items():
        if k not in cfg:
            cfg[k] = json.loads(json.dumps(v))
    cfg.setdefault("salutation_fallback", "Purchasing Manager")
    return cfg


def write_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def current_project():
    """Never bootstraps implicitly during a request; main() initializes it."""
    if not customer_projects.PROJECTS_FILE.exists():
        return None
    return customer_projects.active_project()


def apply_project_context():
    project = current_project()
    if not project:
        return None
    root = customer_projects.ensure_data_dir(project["id"])
    store.configure_data_dir(root)
    core.configure_log_path(root / "sent_log.csv")
    send_snapshots.configure_path(root / "send_snapshots.jsonl")
    return project


def project_account(project):
    return mail_accounts.get_account((project or {}).get("account_id", ""))


def project_send_config(project=None):
    project = project or current_project()
    base = customer_projects.apply_to_config(read_config(), project) if project else read_config()
    account_id = (project or {}).get("account_id", "")
    if project and not account_id:
        raise RuntimeError("当前客户项目还没有绑定发件邮箱，请先在「设置 → 客户项目」里选择或添加邮箱")
    cfg = mail_accounts.resolve_send_config(base, account_id or None)
    ai = ai_writer.public_config()
    cfg["ai_enabled"] = bool(ai.get("enabled")) and not bool((project or {}).get("ai_disabled"))
    cfg["ai_model"] = ai.get("model", "")
    brief = _structure_brief(project)
    cfg["ai_brief"] = brief
    cfg["ai_structure_name"] = brief.get("structure_name", "")
    return cfg


def _structure_brief(project):
    """brief 的框架结构来自项目结构库的当前激活项；无激活项时回退写作约束合并值。"""
    brief = writing_rules.effective_brief(project)
    if project and project.get("id"):
        try:
            item = mail_structures.active(customer_projects.data_dir(project["id"]))
        except RuntimeError:
            item = None
        if item:
            brief["structure"] = item.get("structure", "")
            brief["structure_name"] = item.get("name", "")
            return brief
    brief["structure_name"] = ""
    return brief


def ai_readiness_error(project=None):
    """AI 已启用但缺 Key 时阻止发信，避免以为在用 AI、实际全走模板。"""
    project = project or current_project()
    if project and project.get("ai_disabled"):
        return ""
    ai = ai_writer.public_config()
    if ai.get("enabled") and not ai.get("key_set"):
        return "AI 生成已启用，但还没有填写 API Key；请到设置里补充，或先关闭 AI 生成"
    return ""


def ai_context_config(project=None):
    """生成用的事实配置：不要求已绑定邮箱，供预览和发送共用。"""
    project = project or current_project()
    cfg = customer_projects.apply_to_config(read_config(), project)
    ai = ai_writer.public_config()
    cfg["ai_model"] = ai.get("model", "")
    brief = _structure_brief(project)
    cfg["ai_brief"] = brief
    cfg["ai_structure_name"] = brief.get("structure_name", "")
    return cfg


def account_state_for_project(project=None):
    project = project or current_project()
    project_id = (project or {}).get("id", "")
    state = mail_accounts.public_state(project_id or None)
    if project and project.get("account_id"):
        state["active_account_id"] = project["account_id"]
    return state


def public_config(cfg, project=None, account_id=None):
    """页面配置只含非敏感字段；账户密钥和令牌绝不回传。"""
    base = customer_projects.apply_to_config(cfg, project) if project else cfg
    out = {k: v for k, v in base.items()
           if k not in ("app_password", "body_template", "subject_template", "gmail_api", "ai_brief")}
    resolved = mail_accounts.resolve_send_config(base, account_id or None)
    project_unbound = bool(project) and not str(project.get("account_id") or "").strip()
    active = None if project_unbound else (
        mail_accounts.get_account(account_id) if account_id
        else mail_accounts.active_account((project or {}).get("id") or None))
    active_view = mail_accounts.public_account(active) if active else None
    out["proxy"] = cfg.get("proxy") or {"enabled": False, "host": "127.0.0.1", "port": 7890}
    out["sender_name"] = "" if project_unbound else resolved.get("sender_name", "")
    out["sender_email"] = "" if project_unbound else resolved.get("sender_email", "")
    out["send_channel"] = resolved.get("send_channel", "smtp")
    out["smtp_host"] = resolved.get("smtp_host", "")
    out["smtp_port"] = resolved.get("smtp_port", 465)
    out["account_id"] = "" if project_unbound else resolved.get("account_id", "")
    out["account_label"] = "" if project_unbound else resolved.get("account_label", "")
    out["account_provider"] = "" if project_unbound else resolved.get("account_provider", "")
    out["account_required"] = project_unbound
    out["account_ready_error"] = (
        "当前客户项目还没有绑定发件邮箱，请选择或添加一个邮箱账户"
        if project_unbound else mail_accounts.readiness_error(active))
    out["password_set"] = bool(active_view and active_view.get("password_set"))
    out["gmail"] = active_view["gmail"] if active_view else {
        "configured": False, "authorized": False, "client_id": "",
        "has_secret": False, "email": "",
    }
    accounts = mail_accounts.public_state((project or {}).get("id") or None)
    if account_id:
        accounts["active_account_id"] = account_id
    out["accounts"] = accounts
    if project:
        out["project"] = customer_projects.public_project(project)
    return out


def template_issues(cfg):
    """模板池整体检查"""
    issues = []
    pool = store.load_templates().get("templates", [])
    enabled = [t for t in pool if t.get("enabled", True)]
    if not pool:
        issues.append({"level": "error", "text": "模板池是空的，先到「邮件内容」加一套"})
        return issues, []
    if not enabled:
        issues.append({"level": "error", "text": "所有模板都停用了，至少启用一套"})
        return issues, []

    known = set(sender.build_vars(cfg, {}).keys())
    PLACEHOLDER_WORDS = ("品类", "产品", "公司", "姓名", "名字", "具体", "替换", "填写", "XX", "xx")

    for t in enabled:
        raw = (t.get("subject", "") or "") + "\n" + (t.get("body", "") or "")
        name = t.get("name", "未命名")

        for v in sorted(core.extract_vars(raw)):
            if v not in known:
                hint = "（中文不能当变量名，产品用 {product_en}）" if any('\u4e00' <= c <= '\u9fff' for c in v) else ""
                issues.append({"level": "warn",
                               "text": "模板「%s」里的 {%s} 不会被替换，会原样发给客户%s"
                                       % (name, v, hint)})

        cn = core.extract_cn_placeholders(raw)
        cn_bad = [x for x in cn if any(w in x for w in PLACEHOLDER_WORDS)]
        if cn_bad:
            issues.append({"level": "warn",
                           "text": "模板「%s」里有没替换的占位文字：%s，客户会看到这串中文"
                                   % (name, "、".join("【%s】" % x for x in cn_bad[:4]))})

        if not (t.get("body") or "").strip():
            issues.append({"level": "error", "text": "模板「%s」正文是空的" % name})

    if len(enabled) == 1:
        raw = (enabled[0].get("subject", "") or "") + (enabled[0].get("body", "") or "")
        personal = {v for v in core.extract_vars(raw)
                    if v in ("company", "first_name", "country", "product")}
        has_spin = any("|" in m.group(0) for m in core.SPIN_RE.finditer(raw))
        if not personal and not has_spin:
            issues.append({"level": "warn",
                           "text": "只有一套模板且没有任何个性化变量，所有人收到一模一样的内容"})
    elif len(enabled) < 3:
        issues.append({"level": "info",
                       "text": "当前启用 %d 套模板，建议 3 套以上轮换，内容差异更自然" % len(enabled)})
    return issues, enabled


# ---------------- HTTP ----------------

class Handler(BaseHTTPRequestHandler):
    server_version = "OutreachDesk/2"

    def log_message(self, *a):
        pass

    def _json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _file(self, path, ctype):
        if not path.exists():
            self.send_error(404)
            return
        data = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # ---------- GET ----------

    def _web_auth(self):
        """公网部署时启用密码访问；本机运行保持原有免登录方式。"""
        if not os.environ.get("WEB_AUTH_REQUIRED"):
            return True
        expected = os.environ.get("WEB_AUTH_PASSWORD", "")
        if not expected:
            try:
                expected = json.loads((BASE / "web_auth.json").read_text(encoding="utf-8")).get("password", "")
            except Exception:
                pass
        supplied = self.headers.get("Authorization", "")
        if supplied.startswith("Basic ") and expected:
            try:
                raw = base64.b64decode(supplied[6:]).decode("utf-8")
                user, password = raw.split(":", 1)
                if hmac.compare_digest(user, "workbuddy") and hmac.compare_digest(password, expected):
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Outreach Desk", charset="UTF-8"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self):
        if not self._web_auth():
            return
        u = urlparse(self.path)
        p = u.path

        if p in ("/", "/index.html"):
            return self._file(WEB_DIR / "index.html", "text/html; charset=utf-8")
        if p == "/favicon.ico":
            return self.send_error(404)

        if p == "/oauth/callback":
            return self._oauth_callback(u)

        try:
            if p == "/api/overview":
                project = current_project()
                base_cfg = read_config()
                project_unbound = bool(project) and not str(project.get("account_id") or "").strip()
                try:
                    cfg = project_send_config(project)
                except RuntimeError:
                    # 项目允许先建后绑：未绑定时页面仍要能打开，只是禁止发信。
                    cfg = customer_projects.apply_to_config(base_cfg, project)
                c = store.counts()
                issues, enabled = template_issues(cfg)
                batches = store.list_batches()[:6]

                account = project_account(project) if project else mail_accounts.active_account()
                ready_error = ("当前客户项目还没有绑定发件邮箱，请选择或添加一个邮箱账户"
                               if project_unbound else mail_accounts.readiness_error(account))
                if ready_error:
                    issues.insert(0, {"level": "error", "text": ready_error})
                ai_error = ai_readiness_error(project)
                if ai_error:
                    issues.insert(0, {"level": "error", "text": ai_error})

                if c["total"] == 0:
                    issues.append({"level": "guide",
                                   "text": "第 1 步完成账号设置后，到「线索导入」把名单粘贴进来（支持从 Excel 直接复制）。"})
                elif c["queued"] == 0 and c["raw"] > 0:
                    issues.append({"level": "guide",
                                   "text": "有 %d 条线索还没进任务队列。到「线索导入」点右上角「全部导入任务」。" % c["raw"]})

                daily = int(cfg.get("daily_limit", 25) or 25)
                today_sent = core.sent_today(core.load_log())
                return self._json({
                    "counts": c,
                    "queue": c["queued"],
                    "today_sent": today_sent,
                    "today_quota": max(0, daily - today_sent),
                    "daily_limit": daily,
                    "config": public_config(base_cfg, project=project,
                                            account_id=(project or {}).get("account_id")),
                    "project": customer_projects.public_project(project) if project else None,
                    "projects": (self._projects_payload()["projects"]
                                 if project else []),
                    "ai": ai_writer.public_config(),
                    "preview": preview_mode(),
                    "issues": issues,
                    "templates": [{"id": t["id"], "name": t.get("name", "")} for t in enabled],
                    "batches": batches,
                    "send": sender.snapshot(),
                    "logs": list(reversed(core.load_log()))[:8],
                })

            if p == "/api/leads":
                q = parse_qs(u.query)
                status = (q.get("status", [""])[0] or "").strip()
                items = store.leads_with_meta()
                if status:
                    items = [x for x in items if x["status"] == status]
                return self._json({"leads": items, "counts": store.counts()})

            if p == "/api/templates":
                return self._json(store.load_templates())

            if p == "/api/accounts":
                return self._json(account_state_for_project())

            if p == "/api/ai/status":
                return self._json({"ok": True, **ai_writer.public_config()})

            if p == "/api/structures":
                project = current_project()
                if not project:
                    return self._json({"error": "先选择一个客户项目"}, 400)
                return self._json(mail_structures.public_state(
                    customer_projects.data_dir(project["id"])))

            if p == "/api/writing-rules":
                return self._json(writing_rules.public_state(current_project()))

            if p == "/api/projects":
                return self._json(self._projects_payload())

            if p == "/api/batches":
                return self._json({"batches": store.list_batches()})

            if p.startswith("/api/batch/") and p.endswith("/mail"):
                parts = [x for x in p.split("/") if x]
                bid = parts[-2] if len(parts) >= 2 else ""
                lead_id = (parse_qs(u.query).get("lead") or [""])[0]
                mail = send_snapshots.get(bid, lead_id)
                if not mail:
                    return self._json({"error": "这封邮件没有保存正文快照"}, 404)
                return self._json({"mail": mail})

            if p.startswith("/api/batch/"):
                bid = p.split("/")[-1]
                d = store.batch_detail(bid)
                if not d:
                    return self._json({"error": "批次不存在"}, 404)
                snaps = send_snapshots.summaries(bid)
                for lead in d["leads"]:
                    info = snaps.get(str(lead.get("id")))
                    lead["has_snapshot"] = bool(info)
                    if info:
                        if not lead.get("subject"):
                            lead["subject"] = info.get("subject", "")
                        lead["ai_used"] = bool(info.get("ai_used"))
                        lead["ai_model"] = info.get("ai_model", "")
                        lead["structure_name"] = info.get("structure_name", "")
                d["batch"]["snapshot_count"] = len(snaps)
                return self._json(d)

            if p == "/api/send/status":
                q = parse_qs(u.query)
                since = int(q.get("since", ["0"])[0])
                d = sender.snapshot(since)
                # 把统计一起带上，前端轮询时四个指标才能实时变
                d["counts"] = store.counts()
                cfg2 = read_config()
                daily = int(cfg2.get("daily_limit", 25) or 25)
                today = core.sent_today(core.load_log())
                d["today_sent"] = today
                d["today_quota"] = max(0, daily - today)
                d["daily_limit"] = daily
                return self._json(d)

            if p == "/api/collect/schemes":
                project = current_project()
                return self._json(collect.list_schemes((project or {}).get("id")))

            if p == "/api/collect/download":
                q = parse_qs(u.query)
                target = (q.get("path") or [""])[0]
                if not target:
                    return self._json({"error": "缺少 path"}, 400)
                fp = Path(target)
                base_dir = Path(collect.DEFAULT_DIR).resolve()
                try:
                    inside = fp.resolve().is_relative_to(base_dir)
                except Exception:
                    inside = False
                if not inside or not fp.exists():
                    return self._json({"error": "文件不存在或无权限"}, 404)
                try:
                    data = fp.read_bytes()
                except Exception as e:
                    return self._json({"error": "读取失败: %s" % e}, 500)
                from urllib.parse import quote as _q
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                self.send_header(
                    "Content-Disposition",
                    "attachment; filename*=UTF-8''" + _q(fp.name))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            if p == "/api/collect/dedupe_status":
                return self._json(collect.dedupe_status())

            if p == "/api/collect/classify_status":
                return self._json(collect.classification_status())

            if p == "/api/collect/ledger":
                return self._json(collect.list_ledger())

            if p == "/api/collect/scan":
                q = parse_qs(u.query)
                root = (q.get("root") or [""])[0] or None
                return self._json(collect.scan_dir(root))

            if p == "/api/collect/read_contacts":
                q = parse_qs(u.query)
                target = (q.get("path") or [""])[0]
                if not target:
                    return self._json({"error": "缺少 path"}, 400)
                return self._json(collect.read_contacts(target))

            if p == "/api/collect/page":
                q = parse_qs(u.query)
                target = (q.get("path") or [""])[0]
                if not target:
                    return self._json({"error": "缺少 path"}, 400)
                base_dir = Path(collect.DEFAULT_DIR).resolve()
                try:
                    inside = Path(target).resolve().is_relative_to(base_dir)
                except Exception:
                    inside = False
                if not inside:
                    return self._json({"error": "只允许读取采集目录下的文件"}, 403)
                cols = (q.get("cols") or [""])[0]
                columns = [c for c in cols.split(",") if c] or None
                return self._json(collect.read_page(
                    target,
                    int((q.get("offset") or ["0"])[0]),
                    int((q.get("limit") or ["50"])[0]),
                    columns))

            if p == "/api/collect/extract_names":
                q = parse_qs(u.query)
                target = (q.get("path") or [""])[0]
                if not target:
                    return self._json({"error": "缺少 path"}, 400)
                base = Path(collect.DEFAULT_DIR).resolve()
                try:
                    inside = Path(target).resolve().is_relative_to(base)
                except Exception:
                    inside = False
                if not inside:
                    return self._json({"error": "只允许读取采集目录下的文件"}, 403)
                limit = int((q.get("limit") or ["0"])[0])
                return self._json(collect.extract_names(target, limit or None))

            if p == "/api/collect/preview":
                q = parse_qs(u.query)
                target = (q.get("path") or [""])[0]
                if not target:
                    return self._json({"error": "缺少 path"}, 400)
                base = Path(collect.DEFAULT_DIR).resolve()
                try:
                    inside = Path(target).resolve().is_relative_to(base)
                except Exception:
                    inside = False
                if not inside:
                    return self._json({"error": "只允许读取采集目录下的文件"}, 403)
                return self._json(collect.read_preview(target, int((q.get("limit") or ["60"])[0])))

            if p == "/api/leads/free_email_companies":
                items = store.free_email_leads()
                return self._json({"items": items, "total": len(items)})

            if p == "/api/gmail/status":
                return self._json(gmail_api.status(read_config()))

        except Exception as e:
            return self._json({"error": "%s: %s" % (type(e).__name__, str(e)[:200])}, 500)

        self.send_error(404)

    # ---------- POST ----------

    def do_POST(self):
        if not self._web_auth():
            return
        p = urlparse(self.path).path
        try:
            if p == "/api/config":
                return self._save_config()

            if p == "/api/projects":
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，不能修改客户项目"}, 400)
                project = customer_projects.save_project(self._body())
                return self._json({"ok": True,
                                   "project": customer_projects.public_project(project),
                                   **customer_projects.public_state()})

            if p == "/api/projects/activate":
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，停止或完成本批后才能切换客户项目"}, 400)
                project = customer_projects.activate_project(str(self._body().get("id") or ""))
                apply_project_context()
                return self._json({"ok": True,
                                   "project": customer_projects.public_project(project),
                                   **self._projects_payload()})

            if p == "/api/projects/delete":
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，停止或完成本批后才能删除客户项目"}, 400)
                target_id = str(self._body().get("id") or "").strip()
                if not target_id:
                    return self._json({"error": "请指定要删除的客户项目"}, 400)
                target = customer_projects.get_project(target_id)
                if not target:
                    return self._json({"error": "客户项目不存在"}, 404)
                active_id = (current_project() or {}).get("id")
                customer_projects.delete_project(target_id)
                collect.purge_project(target_id)
                if active_id == target_id:
                    apply_project_context()
                return self._json({"ok": True, "deleted": target.get("name", ""),
                                   **self._projects_payload()})

            if p == "/api/accounts":
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，本批完成或停止后才能修改邮箱账户"}, 400)
                project = current_project()
                if not project:
                    return self._json({"error": "请先创建客户项目，再在项目里添加邮箱账户"}, 400)
                payload = self._body()
                requested = str(payload.get("project_id") or "").strip()
                if requested and requested != project["id"]:
                    return self._json({"error": "邮箱只能添加到已保存的当前客户项目"}, 400)
                payload["project_id"] = project["id"]
                account = mail_accounts.save_account(payload)
                if not project.get("account_id"):
                    project = customer_projects.bind_account(project["id"], account["id"])
                return self._json({"ok": True, "account": mail_accounts.public_account(account),
                                   "project": customer_projects.public_project(project),
                                   **account_state_for_project(project)})

            if p == "/api/accounts/activate":
                inc = self._body()
                account_id = str(inc.get("id") or "")
                project = current_project()
                if project:
                    if sender.snapshot().get("running"):
                        raise RuntimeError("正在发送中，不能切换客户项目邮箱")
                    customer_projects.bind_account(project["id"], account_id)
                account = sender.activate_account(account_id, (project or {}).get("id"))
                return self._json({"ok": True, "account": account,
                                   **account_state_for_project()})

            if p == "/api/accounts/delete":
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，本批完成或停止后才能删除邮箱账户"}, 400)
                account_id = str(self._body().get("id") or "")
                project = current_project()
                account = mail_accounts.get_account(account_id)
                if not account:
                    return self._json({"error": "要删除的邮箱账户不存在"}, 404)
                if project and str(account.get("project_id") or "") not in ("", project["id"]):
                    return self._json({"error": "该邮箱不属于当前客户项目"}, 400)
                mail_accounts.delete_account(account_id)
                if project and project.get("account_id") == account_id:
                    project = customer_projects.save_project({"id": project["id"], "account_id": ""})
                return self._json({"ok": True, "project": customer_projects.public_project(project),
                                   **account_state_for_project(project)})

            if p == "/api/accounts/test":
                return self._test_account(self._body())

            if p == "/api/ai/config":
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，停止或完成本批后才能修改 AI 配置"}, 400)
                ai_writer.save_config(self._body())
                return self._json({"ok": True, **ai_writer.public_config()})

            if p == "/api/structures/save":
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，停止或完成本批后才能修改邮件结构"}, 400)
                project = current_project()
                if not project:
                    return self._json({"error": "先选择一个客户项目"}, 400)
                item = mail_structures.save_item(
                    customer_projects.data_dir(project["id"]), self._body())
                return self._json({"ok": True, "saved": item,
                                   **mail_structures.public_state(
                                       customer_projects.data_dir(project["id"]))})

            if p == "/api/structures/activate":
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，停止或完成本批后才能切换邮件结构"}, 400)
                project = current_project()
                if not project:
                    return self._json({"error": "先选择一个客户项目"}, 400)
                item = mail_structures.activate(
                    customer_projects.data_dir(project["id"]), str(self._body().get("id") or ""))
                return self._json({"ok": True, "active": item,
                                   **mail_structures.public_state(
                                       customer_projects.data_dir(project["id"]))})

            if p == "/api/structures/delete":
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，停止或完成本批后才能删除邮件结构"}, 400)
                project = current_project()
                if not project:
                    return self._json({"error": "先选择一个客户项目"}, 400)
                active_id = mail_structures.delete_item(
                    customer_projects.data_dir(project["id"]), str(self._body().get("id") or ""))
                return self._json({"ok": True, "active_id": active_id,
                                   **mail_structures.public_state(
                                       customer_projects.data_dir(project["id"]))})

            if p == "/api/ai/test":
                result = ai_writer.test_connection()
                return self._json(result, 200 if result.get("ok") else 400)

            if p in ("/api/writing-rules/global", "/api/writing-rules/project"):
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，停止或完成本批后才能修改写作约束"}, 400)
                if p.endswith("/global"):
                    saved = writing_rules.save_global(self._body())
                else:
                    project = current_project()
                    if not project:
                        return self._json({"error": "先选择一个客户项目"}, 400)
                    saved = writing_rules.save_project(project["id"], self._body())
                return self._json({"ok": True, "saved": saved,
                                   **writing_rules.public_state(current_project())})

            if p in ("/api/accounts/gmail/auth-url", "/api/gmail/auth-url"):
                return self._gmail_auth_url(self._body())

            if p == "/api/leads/upload":
                d = self._body()
                filename = str(d.get("filename") or "")
                b64 = str(d.get("data") or "")
                if not b64:
                    return self._json({"error": "没有收到文件内容"}, 400)
                try:
                    raw = base64.b64decode(b64)
                except Exception:
                    return self._json({"error": "文件内容解码失败"}, 400)
                if len(raw) > 12 * 1024 * 1024:
                    return self._json({"error": "文件超过 12MB，先在 Excel 里删掉多余的行"}, 400)
                try:
                    rows = parsers.parse_file(filename, raw)
                    info = parsers.to_records(rows)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)

                if info["missing"]:
                    return self._json({
                        "error": "没找到邮箱列。表头里需要有 email / 邮箱 / 邮件 这类列名，当前表头是：%s"
                                 % "、".join(info["headers"][:8]),
                        "headers": info["headers"],
                        "unknown": info["unknown"],
                    }, 400)

                return self._json({
                    "filename": filename,
                    "headers": info["headers"],
                    "mapping": info["mapping"],
                    "unknown": info["unknown"],
                    "total": info["total"],
                    "preview": info["records"][:8],
                    "records": info["records"],
                })

            if p == "/api/collect/schemes":
                inc = self._body()
                project = current_project()
                project_id = (project or {}).get("id", "")
                if inc.get("delete"):
                    return self._json(collect.delete_scheme(str(inc.get("id") or ""), project_id))
                return self._json(collect.save_scheme(inc, project_id))

            if p == "/api/collect/ledger/range":
                inc = self._body()
                return self._json(collect.ledger_add_range(
                    inc.get("scheme_id"), inc.get("total"), inc.get("range"), inc.get("file")))

            if p == "/api/collect/ensure_layers":
                inc = self._body()
                return self._json(collect.ensure_layers(inc.get("root")))

            if p == "/api/collect/delete_files":
                inc = self._body()
                paths = inc.get("paths") or []
                if not paths:
                    return self._json({"error": "没有选中文件"}, 400)
                return self._json(collect.delete_files(paths, inc.get("root")))

            if p == "/api/collect/exclude":
                inc = self._body()
                src = inc.get("source") or ""
                exc = inc.get("exclude") or ""
                if not src or not exc:
                    return self._json({"error": "缺少 source 或 exclude"}, 400)
                return self._json(
                    collect.exclude_leads(src, exc, inc.get("root"), inc.get("name")))

            if p == "/api/collect/merge":
                inc = self._body()
                src = inc.get("source") or ""
                records = inc.get("records") or []
                if not src:
                    return self._json({"error": "缺少数据源文件"}, 400)
                if not records:
                    return self._json({"error": "没有采集结果"}, 400)
                base_dir = Path(collect.DEFAULT_DIR).resolve()
                try:
                    inside = Path(src).resolve().is_relative_to(base_dir)
                except Exception:
                    inside = False
                if not inside:
                    return self._json({"error": "只允许读取采集目录下的文件"}, 403)
                return self._json(
                    collect.merge_result(src, records, inc.get("root"), inc.get("name")))

            if p == "/api/collect/dedupe":
                inc = self._body()
                paths = inc.get("paths") or []
                if not paths:
                    return self._json({"error": "没有选择文件"}, 400)
                # 多文件合并后整体去重（跨文件也能合掉同一家公司）
                return self._json(collect.dedupe_files(paths, inc.get("root"), inc.get("name")))

            if p == "/api/leads/from_collect":
                inc = self._body()
                recs = inc.get("records") or []
                if not recs:
                    return self._json({"error": "没有可导入的记录"}, 400)
                gate = self._cross_project_gate(recs, inc)
                if gate:
                    return self._json(*gate)
                return self._json(store.merge_collected(recs))

            if p == "/api/leads/import_rows":
                d = self._body()
                records = d.get("records") or []
                if not isinstance(records, list) or not records:
                    return self._json({"error": "没有可导入的记录"}, 400)
                clean = [{k: str(v or "").strip() for k, v in rec.items()} for rec in records]
                gate = self._cross_project_gate(clean, d)
                if gate:
                    return self._json(*gate)
                return self._json(store.merge_leads(clean))

            if p == "/api/leads/import":
                d = self._body()
                text = d.get("csv", "") or ""
                if not text.strip():
                    return self._json({"error": "粘贴的内容是空的"}, 400)
                try:
                    rows, _ = store.parse_csv_text(text)
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                gate = self._cross_project_gate(rows, d)
                if gate:
                    return self._json(*gate)
                return self._json(store.merge_leads(rows))

            if p == "/api/leads/enqueue":
                d = self._body()
                if d.get("all"):
                    items = store.leads_with_meta()
                    ids = [x["id"] for x in items if x["status"] == "raw"]
                else:
                    ids = d.get("ids") or []
                n = store.enqueue(ids)
                return self._json({"queued": n, "counts": store.counts()})

            if p == "/api/leads/retry":
                d = self._body()
                ids = None if d.get("all") else (d.get("ids") or [])
                n = store.retry_failed(ids)
                return self._json({"queued": n, "counts": store.counts()})
            if p == "/api/leads/clear":
                d = self._body()
                scope = (d.get("scope") or "raw").strip()
                items = store.leads_with_meta()
                if scope == "all":
                    ids = [x["id"] for x in items]
                else:
                    ids = [x["id"] for x in items if x["status"] == "raw"]
                drop = set(ids)
                kept = [x for x in store.load_leads() if x["id"] not in drop]
                store.save_leads(kept)
                st = store.load_state()
                for i in ids:
                    st.get("leads", {}).pop(i, None)
                store.save_state(st)
                return self._json({"removed": len(ids), "counts": store.counts()})

            if p == "/api/templates":
                d = self._body()
                pool = {"templates": d.get("templates", []), "strategy": d.get("strategy", "rotate")}
                for t in pool["templates"]:
                    if not t.get("id"):
                        import uuid
                        t["id"] = "T" + uuid.uuid4().hex[:6]
                    t.setdefault("enabled", True)
                    t.setdefault("name", "未命名")
                store.save_templates(pool)
                return self._json({"ok": True, "templates": pool["templates"]})

            if p == "/api/preview":
                return self._preview()

            if p == "/api/gmail/disconnect":
                if sender.snapshot().get("running"):
                    return self._json({"error": "正在发送中，不能断开 Gmail 授权"}, 400)
                project = current_project()
                default_id = (project or {}).get("account_id") or mail_accounts.active_account_id()
                account_id = str(self._body().get("account_id") or "") or default_id
                account = mail_accounts.get_account(account_id)
                if not account or account.get("provider") != "gmail":
                    return self._json({"error": "当前账户不是 Gmail"}, 400)
                mail_accounts.update_gmail_state(account_id, updates={
                    "refresh_token": "", "access_token": "", "expires_at": 0,
                })
                return self._json({"ok": True, **account_state_for_project()})

            if p == "/api/gmail/test":
                project = current_project()
                return self._test_account({
                    "id": (project or {}).get("account_id") or mail_accounts.active_account_id()
                })

            if p == "/api/net-test":
                return self._net_test()

            if p == "/api/send/start":
                if preview_mode():
                    return self._json({"error": "当前是预览版，真实发送已禁用；请回 v1 稳定版发信"}, 400)
                project = current_project()
                if project and not project.get("account_id"):
                    return self._json({"error": "当前客户项目还没有绑定发件邮箱，请先在「设置 → 客户项目」里选择或添加邮箱"}, 400)
                account = project_account(project) if project else mail_accounts.active_account()
                ready_error = mail_accounts.readiness_error(account)
                if ready_error:
                    return self._json({"error": ready_error}, 400)
                ai_error = ai_readiness_error(project)
                if ai_error:
                    return self._json({"error": ai_error}, 400)
                cfg = project_send_config(project)
                issues, enabled = template_issues(cfg)
                bad = [x for x in issues if x["level"] == "error"]
                if bad:
                    return self._json({"error": bad[0]["text"]}, 400)
                ok, bid, total = sender.start(cfg)
                return self._json({"ok": ok, "batch_id": bid, "total": total,
                                   "account": cfg.get("account_label", "")})

            if p == "/api/send/stop":
                sender.stop()
                return self._json({"ok": True})

        except RuntimeError as e:
            return self._json({"error": str(e)}, 400)
        except Exception as e:
            return self._json({"error": "%s: %s" % (type(e).__name__, str(e)[:200])}, 500)

        self.send_error(404)

    # ---------- 具体处理 ----------

    def _gmail_auth_url(self, inc):
        if sender.snapshot().get("running"):
            return self._json({"error": "正在发送中，本批完成或停止后才能修改 Gmail 授权"}, 400)
        project = current_project()
        account_id = (str(inc.get("account_id") or "")
                      or (project or {}).get("account_id")
                      or mail_accounts.active_account_id())
        state = mail_accounts.begin_gmail_oauth(
            account_id,
            str(inc.get("client_id") or "").strip(),
            str(inc.get("client_secret") or "").strip(),
        )
        account = mail_accounts.get_account(account_id)
        ga = account.get("gmail_api") or {}
        if not (ga.get("client_id") and ga.get("client_secret")):
            return self._json({"error": "先填 Client ID 和 Client Secret"}, 400)
        redirect = "http://127.0.0.1:%d/oauth/callback" % self.server.server_port
        return self._json({
            "url": gmail_api.build_auth_url(ga["client_id"], redirect, state=state),
            "redirect_uri": redirect,
            "account_id": account_id,
        })

    def _test_account(self, inc):
        """只验证登录/令牌，不发送邮件。"""
        if sender.snapshot().get("running"):
            return self._json({"ok": False, "error": "正在发送中，本批完成后再测试邮箱"}, 400)
        project = current_project()
        account_id = (str(inc.get("id") or "")
                      or (project or {}).get("account_id")
                      or mail_accounts.active_account_id())
        account = mail_accounts.get_account(account_id)
        if not account:
            return self._json({"ok": False, "error": "邮箱账户不存在"}, 404)
        err = mail_accounts.readiness_error(account)
        if err:
            return self._json({"ok": False, "error": err})
        cfg = mail_accounts.resolve_send_config(read_config(), account_id)
        try:
            if cfg.get("send_channel") == "gmail_api":
                token, extra = gmail_api.ensure_access_token(cfg, core.proxy_of(cfg))
                if extra:
                    mail_accounts.update_gmail_state(account_id, updates=extra)
                return self._json({"ok": True, "channel": "gmail_api", "token_len": len(token)})
            server = core.make_smtp(cfg)
            try:
                server.login(cfg["sender_email"], cfg["app_password"])
            finally:
                try:
                    server.quit()
                except Exception:
                    pass
            return self._json({"ok": True, "channel": "smtp", "target": cfg["smtp_host"]})
        except smtplib.SMTPAuthenticationError:
            return self._json({
                "ok": False,
                "error": "SMTP 登录失败。请确认已开启第三方客户端权限，并使用客户端安全密码或授权码。",
            })
        except (TimeoutError, OSError) as exc:
            return self._json({
                "ok": False,
                "error": "连接邮件服务器失败：%s" % str(exc)[:180],
            })
        except Exception as exc:
            return self._json({"ok": False, "error": str(exc)[:220]})

    def _cross_project_duplicates(self, records, current_id):
        """这些邮箱在其他客户项目是否已存在；只提示，不阻止。"""
        wanted = set()
        for rec in records or []:
            email = str((rec or {}).get("email") or "").strip().lower()
            if email:
                wanted.add(email)
        if not wanted:
            return []
        hits = []
        for project in customer_projects.list_projects():
            pid = str(project.get("id") or "")
            if not pid or pid == current_id:
                continue
            root = customer_projects.data_dir(pid)
            try:
                with (root / "leads.csv").open(encoding="utf-8-sig", newline="") as f:
                    other = {(row.get("email") or "").strip().lower() for row in csv.DictReader(f)}
            except Exception:
                continue
            overlap = wanted & {x for x in other if x}
            if overlap:
                hits.append({"project": project.get("name", ""),
                             "count": len(overlap), "sample": sorted(overlap)[:3]})
        return hits

    def _cross_project_gate(self, records, inc):
        """来源项目校验 + 跨项目重复二次确认；返回拦截响应或 None。"""
        project = current_project()
        if not project:
            return {"error": "还没有客户项目"}, 400
        source = str((inc or {}).get("source_project_id") or "").strip()
        if source and source != project["id"]:
            return {"error": "来源项目与当前项目不一致，请重新从当前项目导入"}, 400
        warnings = self._cross_project_duplicates(records, project["id"])
        if warnings and not bool((inc or {}).get("allow_cross_project")):
            return {"need_confirm": True, "cross_project": warnings,
                    "project": project.get("name", "")}, 200
        return None

    def _project_lead_stats(self, project_id):
        """列表页用的轻量统计：当前项目走内存，其他项目直接读文件。"""
        root = customer_projects.data_dir(project_id)
        total = queued = 0
        try:
            rows = [r for r in (root / "leads.csv").read_text(
                encoding="utf-8-sig").splitlines()[1:] if r.strip()]
            total = len(rows)
        except Exception:
            pass
        try:
            state = json.loads((root / "leads_state.json").read_text(encoding="utf-8"))
            queued = sum(1 for v in (state.get("leads") or {}).values()
                         if str(v.get("status") or "") == "queued")
        except Exception:
            pass
        return total, queued

    def _projects_payload(self):
        data = customer_projects.public_state()
        current_id = (current_project() or {}).get("id")
        for item in data["projects"]:
            if item["id"] == current_id:
                counts = store.counts()
                item["lead_count"] = counts.get("total", 0)
                item["queued_count"] = counts.get("queued", 0)
            else:
                item["lead_count"], item["queued_count"] = self._project_lead_stats(item["id"])
        return data

    def _save_config(self):
        inc = self._body()
        cfg = read_config()
        project = current_project()
        project_payload = {"id": project["id"]} if project else {}

        # 品牌资料、签名、退订语按项目保存；账户字段由 /api/accounts 独立管理。
        for k in ("company_name", "your_city", "signature", "unsubscribe_line"):
            if k in inc:
                if project:
                    project_payload[k] = str(inc[k]).strip()
                else:
                    cfg[k] = str(inc[k]).strip()
        if "salutation_fallback" in inc:
            cfg["salutation_fallback"] = str(inc["salutation_fallback"]).strip()

        # 发送节奏属于项目：每个客户品牌独立一套，互不影响。
        rhythm = project_payload if project else cfg
        for k in ("daily_limit", "min_delay_seconds", "max_delay_seconds",
                  "rest_every", "rest_min_seconds", "rest_max_seconds"):
            if k in inc:
                try:
                    rhythm[k] = int(inc[k])
                except (TypeError, ValueError):
                    pass

        if "delay_sigma" in inc:
            try:
                cfg["delay_sigma"] = max(0.1, min(1.2, float(inc["delay_sigma"])))
            except (TypeError, ValueError):
                pass

        if "rest_probability" in inc:
            try:
                cfg["rest_probability"] = max(0.0, min(1.0, float(inc["rest_probability"])))
            except (TypeError, ValueError):
                pass

        if "dedupe_by_company" in inc:
            cfg["dedupe_by_company"] = bool(inc["dedupe_by_company"])

        if "send_window" in inc:
            w = inc["send_window"] or {}
            rhythm["send_window"] = {
                "enabled": bool(w.get("enabled")),
                "start": str(w.get("start") or "09:00")[:5],
                "end": str(w.get("end") or "18:00")[:5],
                "weekdays_only": bool(w.get("weekdays_only", True)),
            }

        if "proxy" in inc:
            p = inc.get("proxy") or {}
            try:
                pport = int(p.get("port") or 7890)
            except (TypeError, ValueError):
                pport = 7890
            cfg["proxy"] = {
                "enabled": bool(p.get("enabled")),
                "host": str(p.get("host") or "127.0.0.1").strip(),
                "port": pport,
                "type": "socks5",
            }

        # 基本校验
        cfg["min_delay_seconds"] = max(10, int(cfg.get("min_delay_seconds", 90)))
        cfg["max_delay_seconds"] = max(cfg["min_delay_seconds"] + 5, int(cfg.get("max_delay_seconds", 300)))
        cfg["rest_min_seconds"] = max(30, int(cfg.get("rest_min_seconds", 480)))
        cfg["rest_max_seconds"] = max(cfg["rest_min_seconds"] + 30, int(cfg.get("rest_max_seconds", 1200)))
        cfg["daily_limit"] = max(1, min(200, int(cfg.get("daily_limit", 25))))

        write_config(cfg)
        if project:
            project = customer_projects.save_project(project_payload)
        return self._json({"ok": True, "config": public_config(
            cfg, project=project, account_id=(project or {}).get("account_id"))})

    def _preview(self):
        inc = self._body()
        cfg = project_send_config()
        pool = store.load_templates().get("templates", [])
        if not pool:
            return self._json({"error": "模板池是空的"}, 400)

        tpl = None
        tid = inc.get("template_id")
        for t in pool:
            if t["id"] == tid:
                tpl = t
                break
        if tpl is None:
            tpl = next((t for t in pool if t.get("enabled", True)), pool[0])

        known = set(sender.build_vars(cfg, {}).keys())
        raw = (tpl.get("subject", "") or "") + "\n" + (tpl.get("body", "") or "")
        bad = sorted(core.extract_vars(raw) - known)
        if bad:
            return self._json({"error": "模板里有拼错的变量：" +
                                        ", ".join("{%s}" % x for x in bad) + "，会原样发给客户"}, 400)

        items = store.leads_with_meta()
        lead = None
        lid = inc.get("lead_id")
        if lid:
            lead = next((x for x in items if x["id"] == lid), None)
        if lead is None:
            lead = next((x for x in items if x["status"] in ("queued", "raw")), None)
        if lead is None and items:
            lead = items[0]
        if lead is None:
            lead = {"company": "Example Trading Co", "contact_name": "John Smith",
                    "email": "john@example.com", "country": "Germany",
                    "product": "valves", "your_city": "", "diff_1": "", "diff_2": ""}

        subj, body = sender.render_with(tpl, lead, cfg)
        raw_tpl = (tpl.get("subject", "") or "") + "\n" + (tpl.get("body", "") or "")
        used = core.extract_vars(raw_tpl)
        all_vars = sender.build_vars(cfg, lead)
        var_map = [{"key": k, "value": str(all_vars.get(k, ""))}
                   for k in sorted(used) if k in all_vars]

        return self._json({
            "subject": subj,
            "body": body,
            "lead": {k: lead.get(k, "") for k in ("id", "company", "contact_name", "email", "country")},
            "template": {"id": tpl["id"], "name": tpl.get("name", "")},
            "var_map": var_map,
        })

    def _result_page(self, ok, title, detail=""):
        color = "#35D0A0" if ok else "#FF6B7A"
        mark = "✓" if ok else "✕"
        html = """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<title>%(t)s</title><style>
body{margin:0;height:100vh;display:grid;place-items:center;background:#05080F;
color:#E6ECF7;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
.box{text-align:center;padding:44px 56px;border-radius:16px;
background:radial-gradient(70%% 140%% at 50%% 0%%,rgba(76,141,255,.1),transparent 70%%);
border:1px solid rgba(120,165,255,.13);max-width:560px}
.m{font-size:44px;color:%(c)s;margin-bottom:14px;line-height:1}
h1{font-size:19px;font-weight:600;margin:0 0 10px}
p{font-size:13.5px;color:#8A96AE;line-height:1.75;margin:0;word-break:break-all}
a{display:inline-block;margin-top:22px;padding:9px 22px;border-radius:6px;
background:#4C8DFF;color:#04122E;text-decoration:none;font-size:13px;font-weight:600}
</style></head><body><div class="box">
<div class="m">%(mk)s</div><h1>%(t)s</h1><p>%(d)s</p>
<a href="/">回到任务台</a></div></body></html>""" % {
            "t": title, "c": color, "mk": mark, "d": detail,
        }
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _oauth_callback(self, u):
        q = parse_qs(u.query)
        err = (q.get("error") or [""])[0]
        if err:
            return self._result_page(False, "授权被取消", "Google 返回：%s" % err)

        code = (q.get("code") or [""])[0]
        if not code:
            return self._result_page(False, "没有收到授权码", "链接可能已过期，回工具里重新点一次")

        state = (q.get("state") or [""])[0]
        account = None
        if state:
            account_id = state.split(".", 1)[0]
            account = mail_accounts.get_account(account_id)
            if not account or account.get("oauth_state") != state:
                return self._result_page(False, "授权请求已失效",
                                         "请回工作台重新点击「连接 Gmail」，不要复用旧授权链接")
        else:
            # 兼容升级前已经打开、没有 state 的旧授权链接。
            project = current_project()
            active = (project_account(project) if project else mail_accounts.active_account())
            if active and active.get("provider") == "gmail":
                account = active
        if not account or account.get("provider") != "gmail":
            return self._result_page(False, "找不到要授权的 Gmail 账户",
                                     "请回工作台重新选择账户后点击「连接 Gmail」")

        ga = account.get("gmail_api") or {}
        if not (ga.get("client_id") and ga.get("client_secret")):
            return self._result_page(False, "缺少 Client ID / Secret", "先回工具里把这两项填上再授权")

        cfg = mail_accounts.resolve_send_config(read_config(), account["id"])
        redirect = "http://127.0.0.1:%d/oauth/callback" % self.server.server_port
        try:
            d = gmail_api.exchange_code(code, ga["client_id"], ga["client_secret"],
                                        redirect, core.proxy_of(cfg))
        except Exception as e:
            return self._result_page(False, "换取授权失败", str(e)[:300])

        rt = d.get("refresh_token") or ""
        if not rt:
            return self._result_page(False, "没有拿到长期授权",
                                     "Google 只返回了临时 token。到 myaccount.google.com/permissions "
                                     "把这个应用的授权撤销，再重新授权一次")

        mail_accounts.update_gmail_state(account["id"], updates={
            "refresh_token": rt,
            "access_token": d.get("access_token", ""),
            "expires_at": time.time() + int(d.get("expires_in", 3600)),
            "email": account.get("sender_email", ""),
        }, oauth_state="")
        return self._result_page(True, "Gmail 授权成功",
                                 "已经拿到发送权限，可以关掉这个页面回去发信了")

    def _net_test(self):
        """不只看端口通不通，要走完 TLS 握手读到 SMTP banner，和真实发送一致"""
        cfg = project_send_config()
        px = core.proxy_of(cfg)
        use_api = (cfg.get("send_channel") == "gmail_api")
        if use_api:
            host, port = "gmail.googleapis.com", 443
        else:
            host = cfg.get("smtp_host", "smtp.gmail.com")
            port = int(cfg.get("smtp_port", 465))
        via = "代理" if px else "直连"
        target = "%s:%d" % (host, port)
        t0 = time.time()
        sock = None
        stage = "tcp"
        try:
            if px:
                sock = core.socks5_connect(host, port, px[0], px[1], 10)
            else:
                sock = socket.create_connection((host, port), 10)
            tcp_ms = int((time.time() - t0) * 1000)

            stage = "tls"
            ctx = ssl.create_default_context()
            tls = ctx.wrap_socket(sock, server_hostname=host)

            if use_api:
                tls.close()
                return self._json({
                    "ok": True, "via": via, "target": target,
                    "tcp_ms": tcp_ms, "ms": int((time.time() - t0) * 1000),
                    "banner": "Gmail API 端点可达",
                })

            banner = tls.recv(160).decode("utf-8", "replace").strip()
            tls.close()
            return self._json({
                "ok": True, "via": via, "target": target,
                "tcp_ms": tcp_ms, "ms": int((time.time() - t0) * 1000),
                "banner": banner[:90],
            })
        except ssl.SSLError as e:
            try:
                sock.close()
            except Exception:
                pass
            return self._json({
                "ok": False, "via": via, "target": target, "stage": "tls",
                "error": "端口能连上，但 TLS 握手被中断（%s）。线路被干扰了，换代理或改用 587 端口" % type(e).__name__,
            })
        except Exception as e:
            try:
                if sock:
                    sock.close()
            except Exception:
                pass
            return self._json({
                "ok": False, "via": via, "target": target, "stage": stage,
                "error": ("连不上端口（%s）" % type(e).__name__) if stage == "tcp"
                         else ("TLS 失败：%s" % str(e)[:90]),
            })


def _port_listening(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.6)
    try:
        return sock.connect_ex(("127.0.0.1", port)) == 0
    finally:
        sock.close()


def ensure_tcloud_service():
    """本机打开工作台时，自动准备 8787 采集服务；云端部署不拉起本机进程。"""
    if os.environ.get("PORT") or _port_listening(8787):
        return {"ok": True, "started": False}
    service_dir = BASE.parent / "_leadgen" / "tcloud-collect"
    server_file = service_dir / "src" / "server.mjs"
    if not server_file.exists():
        return {"ok": False, "error": "找不到 T 云采集服务"}
    portable_node = BASE.parent / "runtime" / "node" / "node.exe"
    bundled_node = Path.home() / ".workbuddy" / "binaries" / "node" / "versions" / "22.22.2-6" / "node.exe"
    if portable_node.exists():
        node = str(portable_node)
    elif bundled_node.exists():
        node = str(bundled_node)
    else:
        node = "node"
    try:
        with (service_dir / "service.log").open("ab") as log:
            kwargs = {"cwd": str(service_dir), "stdin": subprocess.DEVNULL,
                      "stdout": log, "stderr": subprocess.STDOUT}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            proc = subprocess.Popen([node, str(server_file)], **kwargs)
        deadline = time.time() + 10
        while time.time() < deadline:
            if _port_listening(8787):
                return {"ok": True, "started": True, "pid": proc.pid}
            if proc.poll() is not None:
                break
            time.sleep(0.15)
        return {"ok": False, "error": "T 云服务未就绪，请查看 service.log"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}


def classification_loop():
    """后台接力采集结果：完成后自动进入第二/第三层线索库。"""
    while True:
        collect.sync_completed_tasks()
        time.sleep(15)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8765")))
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    if not (WEB_DIR / "index.html").exists():
        sys.exit("找不到 web/index.html")

    tcloud = ensure_tcloud_service()
    if not tcloud.get("ok"):
        print("\n  警告：%s\n" % tcloud.get("error", "T 云采集服务启动失败"))

    project = customer_projects.active_project()
    if not project:
        sys.exit("客户项目初始化失败")
    # 升级前的邮箱账户没有项目归属，启动时认领到当前项目，避免账户消失。
    customer_projects.assign_orphan_accounts(project["id"])
    # 升级前的项目没有独立节奏配置，从全局 config 复制一次后各自独立。
    customer_projects.ensure_project_rhythms()
    collect.migrate_scheme_projects(customer_projects.list_projects())
    apply_project_context()
    sender.set_send_allowed(not preview_mode())

    url = "http://127.0.0.1:%d" % args.port

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(1)
    in_use = probe.connect_ex(("127.0.0.1", args.port)) == 0
    probe.close()
    if in_use:
        print("\n  任务台已在运行，直接打开浏览器\n  %s\n" % url)
        if not args.no_browser:
            webbrowser.open(url)
            time.sleep(2)
        return

    host = os.environ.get("HOST") or ("0.0.0.0" if os.environ.get("PORT") else "127.0.0.1")
    httpd = ThreadingHTTPServer((host, args.port), Handler)
    if not os.environ.get("OUTREACH_DISABLE_CLASSIFIER"):
        threading.Thread(target=classification_loop, daemon=True, name="lead-classifier").start()
    print("\n  邮件外发任务台已启动\n  %s\n  关闭窗口即停止服务\n" % url)
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")


if __name__ == "__main__":
    main()
