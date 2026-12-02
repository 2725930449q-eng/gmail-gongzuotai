#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地发件账户领域模块。

职责：账户 CRUD、旧配置迁移、敏感字段脱敏、活动账户解析。
不负责 HTTP、OAuth 网络请求或 SMTP 网络请求，便于独立测试和后续扩展。
"""

import copy
import json
import re
import secrets
import threading
import uuid
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).parent
ACCOUNTS_PATH = BASE / "mail_accounts.json"
LEGACY_CONFIG_PATH = BASE / "config.json"
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]+$")
_LOCK = threading.RLock()

PROVIDERS = {
    "gmail": {"label": "Gmail", "smtp_host": "smtp.gmail.com"},
    "aliyun": {"label": "阿里企业邮箱", "smtp_host": "smtp.qiye.aliyun.com"},
    "tencent": {"label": "腾讯企业邮箱", "smtp_host": "smtp.exmail.qq.com"},
}


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:
        raise RuntimeError("邮箱账户文件无法读取，已停止操作以避免覆盖数据：%s" % exc)
    if not isinstance(data, dict):
        raise RuntimeError("邮箱账户文件格式不正确，已停止操作以避免覆盖数据")
    return data


def _write_json(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _legacy_account():
    cfg = _read_json(LEGACY_CONFIG_PATH) or {}
    relevant = any(cfg.get(k) for k in ("sender_email", "app_password", "gmail_api"))
    if not relevant:
        return None
    channel = "gmail_api" if cfg.get("send_channel") == "gmail_api" else "smtp"
    return {
        "id": "A" + uuid.uuid4().hex[:12],
        "label": "现有 Gmail",
        "provider": "gmail",
        "sender_name": str(cfg.get("sender_name") or ""),
        "sender_email": str(cfg.get("sender_email") or "").strip(),
        "send_channel": channel,
        "app_password": str(cfg.get("app_password") or ""),
        "smtp_host": str(cfg.get("smtp_host") or "smtp.gmail.com"),
        "smtp_port": int(cfg.get("smtp_port") or 465),
        "use_ssl": True,
        "use_proxy": True,
        "gmail_api": copy.deepcopy(cfg.get("gmail_api") or {}),
        "oauth_state": "",
        "created_at": _now(),
        "updated_at": _now(),
    }


def _load():
    with _LOCK:
        data = _read_json(ACCOUNTS_PATH)
        if data is None:
            data = {"version": 1, "active_account_id": "", "accounts": []}
            legacy = _legacy_account()
            if legacy:
                data["accounts"].append(legacy)
                data["active_account_id"] = legacy["id"]
            _write_json(ACCOUNTS_PATH, data)
        accounts = data.get("accounts")
        if not isinstance(accounts, list):
            raise RuntimeError("邮箱账户列表格式不正确")
        ids = [str(a.get("id") or "") for a in accounts]
        if any(not x for x in ids) or len(set(ids)) != len(ids):
            raise RuntimeError("邮箱账户 ID 缺失或重复")
        active = str(data.get("active_account_id") or "")
        if active and active not in ids:
            data["active_account_id"] = ids[0] if ids else ""
            _write_json(ACCOUNTS_PATH, data)
        if not isinstance(data.get("active_by_project"), dict):
            # 兼容升级前的单一活动账户：按账户归属项目补成每项目一个指针。
            data["active_by_project"] = {}
            if active in ids:
                owner = next((a.get("project_id") for a in accounts if a.get("id") == active), "")
                if owner:
                    data["active_by_project"][str(owner)] = active
            _write_json(ACCOUNTS_PATH, data)
        return data


def _save(data):
    data["version"] = 1
    _write_json(ACCOUNTS_PATH, data)


def list_accounts(project_id=None):
    """按客户项目返回账户；不传项目时返回全部（仅用于迁移与内部校验）。"""
    accounts = copy.deepcopy(_load()["accounts"])
    wanted = str(project_id or "")
    if wanted:
        accounts = [a for a in accounts if str(a.get("project_id") or "") == wanted]
    return accounts


def active_account_id(project_id=None):
    data = _load()
    pid = str(project_id or "")
    if pid:
        scoped = [a for a in data["accounts"] if str(a.get("project_id") or "") == pid]
        chosen = str((data.get("active_by_project") or {}).get(pid) or "")
        if chosen and any(a.get("id") == chosen for a in scoped):
            return chosen
        return str(scoped[0].get("id") or "") if scoped else ""
    active = str(data.get("active_account_id") or "")
    if active:
        return active
    accounts = data.get("accounts") or []
    return str(accounts[0].get("id") or "") if accounts else ""


def get_account(account_id):
    wanted = str(account_id or "")
    for account in list_accounts():
        if account.get("id") == wanted:
            return account
    return None


def active_account(project_id=None):
    return get_account(active_account_id(project_id))


def public_account(account):
    """只返回页面需要的非敏感字段和凭据是否存在。"""
    ga = account.get("gmail_api") or {}
    provider = account.get("provider") or "gmail"
    return {
        "id": account.get("id", ""),
        "project_id": account.get("project_id", ""),
        "label": account.get("label", ""),
        "provider": provider,
        "provider_label": PROVIDERS.get(provider, PROVIDERS["gmail"])["label"],
        "sender_name": account.get("sender_name", ""),
        "sender_email": account.get("sender_email", ""),
        "send_channel": account.get("send_channel", "smtp"),
        "smtp_host": account.get("smtp_host", ""),
        "smtp_port": int(account.get("smtp_port") or 465),
        "use_ssl": True,
        "use_proxy": bool(account.get("use_proxy")),
        "password_set": bool(account.get("app_password")),
        "gmail": {
            "configured": bool(ga.get("client_id") and ga.get("client_secret")),
            "authorized": bool(ga.get("refresh_token")),
            "client_id": ga.get("client_id", ""),
            "has_secret": bool(ga.get("client_secret")),
            "email": ga.get("email", ""),
        },
        "updated_at": account.get("updated_at", ""),
    }


def public_state(project_id=None):
    return {
        "active_account_id": active_account_id(project_id),
        "accounts": [public_account(a) for a in list_accounts(project_id)],
        "providers": [
            {"id": key, "label": value["label"], "smtp_host": value["smtp_host"], "smtp_port": 465}
            for key, value in PROVIDERS.items()
        ],
    }


def readiness_error(account=None):
    account = account if account is not None else active_account()
    if not account:
        return "还没有发件邮箱，请到「设置 → 邮箱账户」添加。"
    email = str(account.get("sender_email") or "")
    if not EMAIL_RE.match(email):
        return "当前账户的发件邮箱没填或格式不正确。"
    if account.get("send_channel") == "gmail_api":
        if not (account.get("gmail_api") or {}).get("refresh_token"):
            return "当前 Gmail 尚未完成授权，请到「设置 → 邮箱账户」连接 Gmail。"
    elif not account.get("app_password"):
        return "当前企业邮箱尚未填写 SMTP 密码或客户端授权码。"
    if account.get("send_channel") == "smtp":
        if not account.get("smtp_host"):
            return "当前账户尚未填写 SMTP 服务器。"
    return ""


def save_account(payload):
    """新增或更新账户；空密码/空 Secret 表示保留原值。"""
    payload = payload or {}
    with _LOCK:
        data = _load()
        account_id = str(payload.get("id") or "")
        existing = None
        for item in data["accounts"]:
            if item.get("id") == account_id:
                existing = copy.deepcopy(item)
                break
        if account_id and existing is None:
            raise RuntimeError("要编辑的邮箱账户不存在")
        is_new = existing is None
        project_id = str(payload.get("project_id") or "").strip()
        if is_new and not project_id:
            raise RuntimeError("请先选择客户项目，再添加邮箱账户")
        if existing and project_id and str(existing.get("project_id") or "") not in ("", project_id):
            raise RuntimeError("邮箱账户不能跨客户项目移动，请在新项目里单独添加")
        account = existing or {
            "id": "A" + uuid.uuid4().hex[:12],
            "gmail_api": {},
            "created_at": _now(),
        }
        if project_id:
            account["project_id"] = project_id
        provider = str(payload.get("provider") or account.get("provider") or "gmail")
        if provider not in PROVIDERS:
            raise RuntimeError("不支持的邮箱服务商")
        email = str(payload.get("sender_email", account.get("sender_email", "")) or "").strip()
        if not EMAIL_RE.match(email):
            raise RuntimeError("请填写有效的完整发件邮箱地址")
        old_email = str(account.get("sender_email") or "")
        old_provider = str(account.get("provider") or "gmail")
        channel = str(payload.get("send_channel") or account.get("send_channel") or "gmail_api")
        if provider != "gmail":
            channel = "smtp"
        if channel not in ("smtp", "gmail_api") or (channel == "gmail_api" and provider != "gmail"):
            raise RuntimeError("该邮箱服务商不支持所选发送通道")

        # 同一邮箱地址只允许一个账户，避免新增时误填成已有地址而混淆。
        for item in data["accounts"]:
            if item.get("id") != account.get("id") and \
                    str(item.get("sender_email") or "").strip().lower() == email.lower():
                raise RuntimeError("该发件邮箱已在账户「%s」中存在，请勿重复添加"
                                   % (item.get("label") or email))

        account["provider"] = provider
        account["sender_email"] = email
        account["sender_name"] = str(payload.get("sender_name", account.get("sender_name", "")) or "").strip()
        account["label"] = str(payload.get("label", account.get("label", "")) or "").strip()[:60]
        if not account["label"]:
            account["label"] = email
        account["send_channel"] = channel
        default_host = PROVIDERS[provider]["smtp_host"]
        host = str(payload.get("smtp_host", account.get("smtp_host") or default_host) or "").strip()
        if not HOST_RE.match(host):
            raise RuntimeError("SMTP 服务器地址格式不正确")
        try:
            port = int(payload.get("smtp_port", account.get("smtp_port") or 465))
        except (TypeError, ValueError):
            raise RuntimeError("SMTP 端口格式不正确")
        if not 1 <= port <= 65535:
            raise RuntimeError("SMTP 端口超出有效范围")
        account["smtp_host"] = host
        account["smtp_port"] = port
        account["use_ssl"] = True
        default_proxy = provider == "gmail"
        account["use_proxy"] = bool(payload.get("use_proxy", account.get("use_proxy", default_proxy)))

        password = str(payload.get("app_password") or "").strip()
        if password:
            account["app_password"] = password.replace(" ", "") if provider == "gmail" else password
        elif payload.get("clear_password"):
            account["app_password"] = ""
        else:
            account.setdefault("app_password", "")

        ga = account.setdefault("gmail_api", {})
        incoming_ga = payload.get("gmail_api") or {}
        if str(incoming_ga.get("client_id") or "").strip():
            ga["client_id"] = str(incoming_ga["client_id"]).strip()
        if str(incoming_ga.get("client_secret") or "").strip():
            ga["client_secret"] = str(incoming_ga["client_secret"]).strip()
        if provider == "gmail" and channel == "gmail_api" and is_new is False:
            if email.lower() != old_email.lower() or provider != old_provider:
                ga.update({"refresh_token": "", "access_token": "", "expires_at": 0})
        account["oauth_state"] = account.get("oauth_state", "")
        account["updated_at"] = _now()
        if is_new:
            data["accounts"].append(account)
            data.setdefault("active_by_project", {})[account.get("project_id", "")] = account["id"]
            if not data.get("active_account_id"):
                data["active_account_id"] = account["id"]
        else:
            data["accounts"] = [account if x.get("id") == account_id else x for x in data["accounts"]]
        _save(data)
        return copy.deepcopy(account)


def activate_account(account_id, project_id=None):
    with _LOCK:
        data = _load()
        wanted = str(account_id or "")
        account = next((x for x in data["accounts"] if x.get("id") == wanted), None)
        if not account:
            raise RuntimeError("要切换的邮箱账户不存在")
        if project_id and str(account.get("project_id") or "") not in ("", str(project_id)):
            raise RuntimeError("该邮箱不属于当前客户项目")
        target_project = str(project_id or account.get("project_id") or "")
        data.setdefault("active_by_project", {})[target_project] = wanted
        data["active_account_id"] = wanted
        _save(data)
        return copy.deepcopy(account)


def delete_account(account_id):
    with _LOCK:
        data = _load()
        wanted = str(account_id or "")
        kept = [x for x in data["accounts"] if x.get("id") != wanted]
        if len(kept) == len(data["accounts"]):
            raise RuntimeError("要删除的邮箱账户不存在")
        data["accounts"] = kept
        if data.get("active_account_id") == wanted:
            data["active_account_id"] = kept[0]["id"] if kept else ""
        by_project = data.setdefault("active_by_project", {})
        for pid, aid in list(by_project.items()):
            if aid != wanted:
                continue
            remaining = [x["id"] for x in kept if str(x.get("project_id") or "") == str(pid)]
            if remaining:
                by_project[pid] = remaining[0]
            else:
                by_project.pop(pid, None)
        _save(data)
        return active_account_id()


def update_gmail_state(account_id, updates=None, oauth_state=None):
    """更新指定 Gmail 的令牌或 OAuth state，不触碰其他账户。"""
    with _LOCK:
        data = _load()
        for account in data["accounts"]:
            if account.get("id") == str(account_id or "") and account.get("provider") == "gmail":
                if updates:
                    account.setdefault("gmail_api", {}).update(copy.deepcopy(updates))
                if oauth_state is not None:
                    account["oauth_state"] = str(oauth_state)
                account["updated_at"] = _now()
                _save(data)
                return copy.deepcopy(account)
        raise RuntimeError("对应的 Gmail 账户不存在")


def begin_gmail_oauth(account_id, client_id="", client_secret=""):
    account = get_account(account_id)
    if not account or account.get("provider") != "gmail":
        raise RuntimeError("请选择要授权的 Gmail 账户")
    payload = {
        "id": account_id,
        "send_channel": "gmail_api",
        "gmail_api": {"client_id": client_id, "client_secret": client_secret},
    }
    account = save_account(payload)
    ga = account.get("gmail_api") or {}
    if not (ga.get("client_id") and ga.get("client_secret")):
        raise RuntimeError("先填写 Client ID 和 Client Secret")
    state = "%s.%s" % (account_id, secrets.token_urlsafe(18))
    update_gmail_state(account_id, oauth_state=state)
    return state


def resolve_send_config(base_cfg, account_id=None):
    """把全局发送设置与指定/活动账户合成一次发送的只读快照。"""
    cfg = copy.deepcopy(base_cfg or {})
    account = get_account(account_id) if account_id else active_account()
    if not account:
        cfg.update({"account_id": "", "account_label": "", "account_provider": ""})
        return cfg
    cfg.update({
        "account_id": account.get("id", ""),
        "account_label": account.get("label", ""),
        "account_provider": account.get("provider", ""),
        "sender_name": account.get("sender_name", ""),
        "sender_email": account.get("sender_email", ""),
        "send_channel": account.get("send_channel", "smtp"),
        "app_password": account.get("app_password", ""),
        "smtp_host": account.get("smtp_host", ""),
        "smtp_port": int(account.get("smtp_port") or 465),
        "gmail_api": copy.deepcopy(account.get("gmail_api") or {}),
        "_accounts_resolved": True,
    })
    proxy = dict(cfg.get("proxy") or {})
    if cfg["send_channel"] == "smtp":
        proxy["enabled"] = bool(proxy.get("enabled") and account.get("use_proxy"))
    cfg["proxy"] = proxy
    return cfg
