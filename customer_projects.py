#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Customer project registry and isolated project data directories.

A project is one client company/brand. It owns one current sender identity,
one primary mailbox, one set of leads, templates, batches and sent records.
"""

import copy
import hashlib
import json
import shutil
import threading
import uuid
from datetime import datetime
from pathlib import Path

import mail_accounts
import mail_structures
import writing_rules

BASE = Path(__file__).parent
PROJECTS_FILE = BASE / "projects.json"
PROJECTS_DIR = BASE / "projects"
_LEGACY_FILES = ("leads.csv", "leads_state.json", "batches.json",
                 "templates.json", "sent_log.csv")
_LOCK = threading.RLock()

PROJECT_FIELDS = (
    "name", "industry", "products", "advantages", "certifications",
    "target_markets", "language", "sender_name", "sender_title",
    "signature", "company_name", "your_city", "unsubscribe_line",
)

# 发送节奏属于项目：每个客户品牌独立一套，互不影响。
RHYTHM_FIELDS = ("daily_limit", "min_delay_seconds", "max_delay_seconds",
                 "rest_every", "rest_min_seconds", "rest_max_seconds")
DEFAULT_RHYTHM = {
    "daily_limit": 25,
    "min_delay_seconds": 60,
    "max_delay_seconds": 180,
    "rest_every": 8,
    "rest_min_seconds": 480,
    "rest_max_seconds": 1200,
    "send_window": {"enabled": True, "start": "09:00", "end": "18:00",
                    "weekdays_only": False},
}


def _int_or(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _normalize_window(value, base):
    base = copy.deepcopy(base or DEFAULT_RHYTHM["send_window"])
    value = value or {}
    return {
        "enabled": bool(value.get("enabled", base.get("enabled", True))),
        "start": str(value.get("start") or base.get("start") or "09:00")[:5],
        "end": str(value.get("end") or base.get("end") or "18:00")[:5],
        "weekdays_only": bool(value.get("weekdays_only", base.get("weekdays_only", False))),
    }


def _apply_rhythm(project, payload):
    """只覆盖 payload 里出现的节奏字段，其余保留项目自己的值。"""
    for key in RHYTHM_FIELDS:
        if key in payload:
            project[key] = _int_or(payload.get(key), project.get(key, DEFAULT_RHYTHM[key]))
    project["daily_limit"] = max(1, min(200, _int_or(
        project.get("daily_limit"), DEFAULT_RHYTHM["daily_limit"])))
    project["min_delay_seconds"] = max(10, _int_or(
        project.get("min_delay_seconds"), DEFAULT_RHYTHM["min_delay_seconds"]))
    project["max_delay_seconds"] = max(
        project["min_delay_seconds"] + 5,
        _int_or(project.get("max_delay_seconds"), DEFAULT_RHYTHM["max_delay_seconds"]))
    project["rest_every"] = max(1, _int_or(
        project.get("rest_every"), DEFAULT_RHYTHM["rest_every"]))
    project["rest_min_seconds"] = max(30, _int_or(
        project.get("rest_min_seconds"), DEFAULT_RHYTHM["rest_min_seconds"]))
    project["rest_max_seconds"] = max(
        project["rest_min_seconds"] + 30,
        _int_or(project.get("rest_max_seconds"), DEFAULT_RHYTHM["rest_max_seconds"]))
    if "send_window" in payload or "send_window" not in project:
        project["send_window"] = _normalize_window(
            payload.get("send_window"), project.get("send_window"))


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception as exc:
        raise RuntimeError("项目文件无法读取，已停止操作：%s" % exc)


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _new_project_from_legacy():
    account = mail_accounts.active_account()
    try:
        cfg = _read_json(BASE / "config.json", {}) or {}
    except Exception:
        cfg = {}
    name = str((account or {}).get("label") or cfg.get("company_name") or "默认客户项目").strip()
    account_id = str((account or {}).get("id") or "")
    seed = "%s|%s" % (name, account_id or uuid.uuid4().hex)
    project_id = "P" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
    sender_name = str((account or {}).get("sender_name") or cfg.get("sender_name") or "")
    return {
        "id": project_id,
        "name": name,
        "industry": "",
        "products": "",
        "advantages": "",
        "certifications": "",
        "target_markets": "",
        "language": "English",
        "sender_name": sender_name,
        "sender_title": "",
        "signature": str(cfg.get("signature") or ""),
        "company_name": str(cfg.get("company_name") or name),
        "your_city": str(cfg.get("your_city") or ""),
        "account_id": account_id,
        "status": "active",
        "created_at": _now(),
        "updated_at": _now(),
    }


def ensure_data_dir(project_id):
    """Create a project data directory with safe empty files when needed."""
    root = PROJECTS_DIR / str(project_id)
    root.mkdir(parents=True, exist_ok=True)
    from store import LEAD_COLUMNS
    defaults = {
        "leads.csv": ",".join(LEAD_COLUMNS) + "\n",
        "leads_state.json": json.dumps({"leads": {}}, ensure_ascii=False) + "\n",
        "batches.json": json.dumps({"batches": []}, ensure_ascii=False) + "\n",
        "templates.json": json.dumps({"templates": [], "strategy": "rotate"}, ensure_ascii=False) + "\n",
        "sent_log.csv": "",
    }
    for name, content in defaults.items():
        path = root / name
        if not path.exists():
            path.write_text(content, encoding="utf-8")
    mail_structures.ensure_builtins(root)
    return root


def _bootstrap():
    project = _new_project_from_legacy()
    target = PROJECTS_DIR / project["id"]
    target.mkdir(parents=True, exist_ok=True)
    for name in _LEGACY_FILES:
        source = BASE / name
        destination = target / name
        if source.exists() and source.is_file() and not destination.exists():
            shutil.copy2(source, destination)
    ensure_data_dir(project["id"])
    data = {"version": 1, "active_project_id": project["id"], "projects": [project]}
    _write_json(PROJECTS_FILE, data)
    return data


def _load():
    with _LOCK:
        data = _read_json(PROJECTS_FILE)
        if data is None:
            data = _bootstrap()
        projects = data.get("projects")
        if not isinstance(projects, list):
            raise RuntimeError("客户项目列表格式不正确")
        ids = [str(x.get("id") or "") for x in projects]
        if any(not x for x in ids) or len(set(ids)) != len(ids):
            raise RuntimeError("客户项目 ID 缺失或重复")
        active = str(data.get("active_project_id") or "")
        if projects and active not in ids:
            data["active_project_id"] = ids[0]
            _write_json(PROJECTS_FILE, data)
        for project in projects:
            ensure_data_dir(project["id"])
        return data


def _save(data):
    data["version"] = 1
    _write_json(PROJECTS_FILE, data)


def list_projects():
    return copy.deepcopy(_load()["projects"])


def get_project(project_id):
    wanted = str(project_id or "")
    return next((copy.deepcopy(x) for x in list_projects() if x.get("id") == wanted), None)


def active_project_id():
    data = _load()
    active = str(data.get("active_project_id") or "")
    if active:
        return active
    projects = data.get("projects") or []
    return str(projects[0]["id"]) if projects else ""


def active_project():
    return get_project(active_project_id())


def data_dir(project_id):
    return ensure_data_dir(str(project_id))


def active_data_dir():
    project = active_project()
    if not project:
        raise RuntimeError("还没有客户项目")
    return ensure_data_dir(project["id"])


def public_project(project):
    if not project:
        return None
    account = mail_accounts.get_account(project.get("account_id")) or {}
    out = {k: project.get(k, "") for k in PROJECT_FIELDS}
    out.update({
        "id": project.get("id", ""),
        "account_id": project.get("account_id", ""),
        "account_bound": bool(str(project.get("account_id") or "").strip()),
        "account_label": account.get("label", ""),
        "account_email": account.get("sender_email", ""),
        "status": project.get("status", "active"),
        "created_at": project.get("created_at", ""),
        "updated_at": project.get("updated_at", ""),
    })
    return out


def public_state():
    projects = list_projects()
    return {
        "active_project_id": active_project_id(),
        "projects": [public_project(x) for x in projects],
    }


def project_for_account(account_id):
    wanted = str(account_id or "")
    for project in list_projects():
        if project.get("account_id") == wanted:
            return copy.deepcopy(project)
    return None


def projects_using_account(account_id):
    if not PROJECTS_FILE.exists():
        return []
    wanted = str(account_id or "")
    return [copy.deepcopy(x) for x in list_projects() if x.get("account_id") == wanted]


def save_project(payload):
    payload = payload or {}
    with _LOCK:
        data = _load()
        project_id = str(payload.get("id") or "")
        existing = None
        for item in data["projects"]:
            if item.get("id") == project_id:
                existing = copy.deepcopy(item)
                break
        if project_id and existing is None:
            raise RuntimeError("要编辑的客户项目不存在")
        project = existing or {
            "id": "P" + uuid.uuid4().hex[:12],
            "status": "active",
            "created_at": _now(),
        }
        for key in PROJECT_FIELDS:
            if key in payload:
                project[key] = str(payload.get(key) or "").strip()
        if existing is None:
            project.update(copy.deepcopy(DEFAULT_RHYTHM))
        _apply_rhythm(project, payload)
        if "ai_disabled" in payload:
            project["ai_disabled"] = bool(payload.get("ai_disabled"))
        if "ai_avoid" in payload:
            project["ai_avoid"] = str(payload.get("ai_avoid") or "").strip()[:600]
        project.setdefault("name", "")
        project.setdefault("sender_name", "")
        project.setdefault("company_name", project.get("name", ""))
        project.setdefault("language", "English")
        project["name"] = str(project.get("name") or "").strip()
        if not project["name"]:
            raise RuntimeError("请填写客户项目名称")
        name_key = project["name"].casefold()
        if any(x.get("id") != project.get("id") and str(x.get("name") or "").casefold() == name_key
               for x in data["projects"]):
            raise RuntimeError("客户项目名称已存在")
        account_id = str(payload.get("account_id", project.get("account_id", "")) or "").strip()
        account = None
        if account_id:
            account = mail_accounts.get_account(account_id)
            if not account:
                raise RuntimeError("所选发件邮箱不存在，请重新选择")
            owner = str(account.get("project_id") or "")
            if owner and owner != project.get("id"):
                raise RuntimeError("该邮箱属于另一个客户项目，不能跨项目绑定")
            if not owner:
                # 升级前的历史账户没有归属，绑定即认领到当前项目。
                account = mail_accounts.save_account({"id": account_id, "project_id": project["id"]})
        # 允许先建项目、稍后再绑邮箱；未绑定时发送会被拦截。
        project["account_id"] = account_id
        if account_id:
            # 项目主邮箱即该项目当前使用的账户，保证多账户时指针不漂移。
            mail_accounts.activate_account(account_id, project["id"])
        if account and not str(project.get("sender_name") or "").strip():
            project["sender_name"] = str(account.get("sender_name") or "")
        project["updated_at"] = _now()
        if existing is None:
            data["projects"].append(project)
            if not data.get("active_project_id"):
                data["active_project_id"] = project["id"]
        else:
            data["projects"] = [project if x.get("id") == project["id"] else x for x in data["projects"]]
        _save(data)
        ensure_data_dir(project["id"])
        if account_id:
            try:
                mail_accounts.save_account({"id": account_id, "sender_name": project.get("sender_name", "")})
            except Exception:
                pass
        return copy.deepcopy(project)


def activate_project(project_id):
    with _LOCK:
        data = _load()
        wanted = str(project_id or "")
        project = next((x for x in data["projects"] if x.get("id") == wanted), None)
        if not project:
            raise RuntimeError("要切换的客户项目不存在")
        # 允许切到尚未绑定邮箱的项目；只有"绑定了但账户丢失"才需要报错。
        account_id = str(project.get("account_id") or "")
        if account_id and not mail_accounts.get_account(account_id):
            raise RuntimeError("该项目的主发件邮箱不存在，请先在项目设置中重新绑定")
        data["active_project_id"] = wanted
        _save(data)
        ensure_data_dir(wanted)
        return copy.deepcopy(project)


def bind_account(project_id, account_id):
    project = get_project(project_id)
    if not project:
        raise RuntimeError("客户项目不存在")
    return save_project({"id": project_id, "account_id": account_id})


def assign_orphan_accounts(default_project_id=None):
    """把升级前没有归属项目的账户认领到当前项目，避免账户在页面里消失。"""
    if not list_projects():
        return 0
    target = str(default_project_id or active_project_id() or "")
    if not target:
        return 0
    moved = 0
    for account in mail_accounts.list_accounts():
        if str(account.get("project_id") or ""):
            continue
        mail_accounts.save_account({"id": account["id"], "project_id": target})
        mail_accounts.activate_account(account["id"], target)
        moved += 1
    if moved:
        project = get_project(target)
        if project and not project.get("account_id"):
            save_project({"id": target, "account_id": mail_accounts.active_account_id(target)})
    return moved


def delete_project(project_id):
    """删除客户项目及其数据目录和归属邮箱；至少保留一个项目。"""
    with _LOCK:
        data = _load()
        wanted = str(project_id or "")
        project = next((x for x in data["projects"] if x.get("id") == wanted), None)
        if not project:
            raise RuntimeError("要删除的客户项目不存在")
        if len(data["projects"]) <= 1:
            raise RuntimeError("至少要保留一个客户项目")
        data["projects"] = [x for x in data["projects"] if x.get("id") != wanted]
        if data.get("active_project_id") == wanted:
            data["active_project_id"] = data["projects"][0]["id"]
        _save(data)
        for account in mail_accounts.list_accounts(wanted):
            try:
                mail_accounts.delete_account(account["id"])
            except Exception:
                pass
        root = PROJECTS_DIR / wanted
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)
        writing_rules.forget_project(wanted)
        return copy.deepcopy(project)


def ensure_project_rhythms():
    """给升级前没有节奏字段的项目，从全局 config 复制一次；之后各项目独立。"""
    moved = 0
    for project in list_projects():
        if all(k in project for k in RHYTHM_FIELDS) and "send_window" in project:
            continue
        try:
            cfg = _read_json(BASE / "config.json", {}) or {}
        except Exception:
            cfg = {}
        payload = {"id": project["id"]}
        for key in RHYTHM_FIELDS:
            if key in cfg:
                payload[key] = cfg[key]
        if isinstance(cfg.get("send_window"), dict):
            payload["send_window"] = cfg["send_window"]
        save_project(payload)
        moved += 1
    return moved


def apply_to_config(cfg, project=None):
    project = project or active_project()
    out = copy.deepcopy(cfg or {})
    if not project:
        return out
    out["project_id"] = project.get("id", "")
    out["project_name"] = project.get("name", "")
    out["company_name"] = project.get("company_name") or project.get("name", "")
    out["your_city"] = project.get("your_city", "")
    out["signature"] = project.get("signature", "")
    out["unsubscribe_line"] = project.get("unsubscribe_line", out.get("unsubscribe_line", ""))
    out["project_language"] = project.get("language", "English")
    # AI 生成需要的事实底稿：只允许使用项目里已确认的内容。
    for key in ("industry", "products", "advantages", "certifications", "target_markets"):
        out[key] = project.get(key, out.get(key, ""))
    out["sender_title"] = project.get("sender_title", out.get("sender_title", ""))
    out["ai_disabled"] = bool(project.get("ai_disabled"))
    out["ai_avoid"] = project.get("ai_avoid", "")
    for key in RHYTHM_FIELDS:
        if key in project:
            out[key] = project[key]
    if isinstance(project.get("send_window"), dict):
        out["send_window"] = copy.deepcopy(project["send_window"])
    return out
