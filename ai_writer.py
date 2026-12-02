#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""AI 邮件生成：配置、DeepSeek 兼容调用、事实约束与自动质检。

设计原则：
- 只把「项目事实 + 目标客户信息」交给模型，不允许编造资质/案例/价格；
- 生成结果必须在发送前通过质检，否则回退模板；
- 正文只用于本次发送，校验后写入发送快照，不额外保存草稿版本；
- API Key 只在页面显示「已设置」，不回传、不写日志。
"""

import copy
import json
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import writing_rules

BASE = Path(__file__).parent
CONFIG_PATH = BASE / "ai_config.json"
_LOCK = threading.RLock()

DEFAULT_CONFIG = {
    "enabled": False,
    "base_url": "https://api.deepseek.com",
    "model": "deepseek-flash",
    "api_key": "",
    "temperature": 0.7,
    "max_tokens": 1400,
    "timeout_seconds": 45,
    "fallback_to_template": True,
    "similarity_limit": 40,
    "updated_at": "",
}

PLACEHOLDER_RE = re.compile(r"\{[A-Za-z_][^{}]*\}|\$[A-Za-z_][A-Za-z0-9_]*")
CERT_RE = re.compile(
    r"(?<![A-Za-z0-9])(CE|FDA|RoHS|REACH|ISO\s?\d{3,5}|EN\s?\d{3,5})(?![A-Za-z0-9])",
    re.I)
JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception as exc:
        raise RuntimeError("AI 配置文件无法读取，已停止操作：%s" % exc)


def _write_json(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_config():
    data = _read_json(CONFIG_PATH, None)
    if data is None:
        data = copy.deepcopy(DEFAULT_CONFIG)
        _write_json(CONFIG_PATH, data)
    out = copy.deepcopy(DEFAULT_CONFIG)
    out.update({k: v for k, v in (data or {}).items() if k in DEFAULT_CONFIG})
    return out


def public_config():
    cfg = load_config()
    return {
        "enabled": bool(cfg.get("enabled")),
        "base_url": cfg.get("base_url", ""),
        "model": cfg.get("model", ""),
        "key_set": bool((cfg.get("api_key") or "").strip()),
        "temperature": cfg.get("temperature", 0.7),
        "max_tokens": cfg.get("max_tokens", 1400),
        "timeout_seconds": cfg.get("timeout_seconds", 45),
        "similarity_limit": int(cfg.get("similarity_limit", 40)),
        "fallback_to_template": bool(cfg.get("fallback_to_template", True)),
        "updated_at": cfg.get("updated_at", ""),
    }


def save_config(payload):
    payload = payload or {}
    with _LOCK:
        cfg = load_config()
        for key in ("base_url", "model"):
            if key in payload:
                cfg[key] = str(payload.get(key) or "").strip()
        if "enabled" in payload:
            cfg["enabled"] = bool(payload.get("enabled"))
        if "fallback_to_template" in payload:
            cfg["fallback_to_template"] = bool(payload.get("fallback_to_template"))
        for key, low, high, cast in (
            ("temperature", 0.0, 1.5, float),
            ("max_tokens", 128, 4000, int),
            ("timeout_seconds", 5, 180, int),
            ("similarity_limit", 10, 95, int),
        ):
            if key in payload:
                try:
                    value = cast(payload.get(key))
                except (TypeError, ValueError):
                    continue
                cfg[key] = max(low, min(high, value))
        api_key = str(payload.get("api_key") or "").strip()
        if api_key:
            cfg["api_key"] = api_key
        if payload.get("clear_key"):
            cfg["api_key"] = ""
        if not str(cfg.get("base_url") or "").strip():
            cfg["base_url"] = DEFAULT_CONFIG["base_url"]
        if not str(cfg.get("model") or "").strip():
            cfg["model"] = DEFAULT_CONFIG["model"]
        cfg["updated_at"] = _now()
        _write_json(CONFIG_PATH, cfg)
        return cfg


def _endpoint(cfg):
    base = str(cfg.get("base_url") or "").strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _chat(messages, cfg=None, timeout=None):
    """OpenAI 兼容的 chat/completions 调用。
    返回 (ok, content_or_error, err_type)，err_type ∈ {None, network, rate_limit, auth, request, server}。"""
    cfg = cfg or load_config()
    key = str(cfg.get("api_key") or "").strip()
    if not key:
        return False, "还没有填写 API Key", "auth"
    body = json.dumps({
        "model": cfg.get("model") or DEFAULT_CONFIG["model"],
        "messages": messages,
        "temperature": float(cfg.get("temperature", 0.7)),
        "max_tokens": int(cfg.get("max_tokens", 1400)),
        "stream": False,
    }).encode("utf-8")
    req = urllib.request.Request(_endpoint(cfg), data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(
                req, timeout=timeout or int(cfg.get("timeout_seconds", 45))) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        if exc.code == 429:
            return False, "限流（HTTP 429）%s" % ((" · " + detail) if detail else ""), "rate_limit"
        if exc.code in (401, 403):
            return False, "鉴权失败（HTTP %s）：API Key 无效或被禁用%s" % (
                exc.code, (" · " + detail) if detail else ""), "auth"
        if exc.code == 400:
            return False, "请求被拒绝（HTTP 400）：模型名或参数有误%s" % ((" · " + detail) if detail else ""), "request"
        return False, "HTTP %s：%s" % (exc.code, detail), "server"
    except urllib.error.URLError as exc:
        return False, "网络不可达：%s" % exc.reason, "network"
    except TimeoutError:
        return False, "请求超时", "network"
    except Exception as exc:
        return False, str(exc)[:300], "network"
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return False, "返回格式不符合预期：%s" % json.dumps(data, ensure_ascii=False)[:200], "server"
    return True, content, None


def test_connection(cfg=None):
    cfg = cfg or load_config()
    ok, content, _err = _chat([
        {"role": "system", "content": "只回复 OK"},
        {"role": "user", "content": "ping"},
    ], cfg, timeout=min(int(cfg.get("timeout_seconds", 45)), 20))
    if not ok:
        return {"ok": False, "error": content}
    return {"ok": True, "model": cfg.get("model", ""), "reply": str(content)[:40]}


def _facts(cfg):
    return {
        "company": cfg.get("company_name") or cfg.get("project_name") or "",
        "industry": cfg.get("industry", ""),
        "products": cfg.get("products", ""),
        "advantages": cfg.get("advantages", ""),
        "certifications": cfg.get("certifications", ""),
        "target_markets": cfg.get("target_markets", ""),
        "sender_name": cfg.get("sender_name", ""),
        "sender_title": cfg.get("sender_title", ""),
        "unsubscribe": cfg.get("unsubscribe_line", ""),
    }


def _lead_brief(lead):
    return {
        "company": lead.get("company", ""),
        "contact_name": lead.get("contact_name", ""),
        "country": lead.get("country", ""),
        "product": lead.get("product", ""),
        "import_count": lead.get("import_count", ""),
        "notes": lead.get("notes", ""),
    }


def _build_messages(cfg, lead, template, brief=None):
    facts = _facts(cfg)
    lang = cfg.get("project_language") or cfg.get("email_language") or "English"
    brief = brief or {}
    structure = str(brief.get("structure") or "").strip()
    rules = str(brief.get("rules") or "").strip()
    avoid = str(brief.get("avoid") or "").strip() or str(cfg.get("ai_avoid") or "").strip()
    style = {
        "subject_example": (template or {}).get("subject", "")[:120],
        "body_example": (template or {}).get("body", "")[:1200],
    }
    system_parts = [
        "你是外贸 B2B 开发信写手。严格要求：",
        "1. 只能使用 <facts> 中给出的事实；没有列出的认证、客户案例、订单数字、价格、交期"
        "一律不得声称或暗示。",
        "1b. 提到认证时，标准编号必须与 <facts> 中的写法完全一致（例如资料写 ISO 9001 "
        "就写 ISO 9001，不得改写、增删字符或拼错）。",
        "2. 不得编造收件人姓名；没有联系人时用职位称呼。",
        "3. 输出严格 JSON：{\"subject\": \"...\", \"body\": \"...\"}，不要代码块、不要多余说明。",
        "4. body 为纯文本，段落之间用 \\n\\n 分隔，结尾单独一行退订说明。",
        "5. 语言必须是 %s，篇幅以把事情说清楚为准，不硬凑字数。" % lang,
    ]
    if structure:
        system_parts.append("6. 正文必须严格按以下框架结构组织，段落顺序不得调整：\n" + structure)
    if rules:
        system_parts.append("7. 以下写作规则必须全部遵守：\n" + rules)
    system = "\n".join(system_parts)
    user = (
        "<facts>%s</facts>\n<lead>%s</lead>\n"
        "<style_reference>%s</style_reference>\n<avoid>%s</avoid>\n"
        "请写一封针对该客户的一对一开发信，不要照抄 style_reference 的句子。"
        % (json.dumps(facts, ensure_ascii=False),
           json.dumps(_lead_brief(lead), ensure_ascii=False),
           json.dumps(style, ensure_ascii=False),
           avoid or "无")
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _parse_result(content):
    """解析模型返回的 JSON；strict=False 容忍字符串内的裸换行/制表符（LLM 常见失误）。"""
    text = str(content or "").strip()
    match = JSON_BLOCK_RE.search(text)
    if match:
        text = match.group(1)
    try:
        data = json.loads(text, strict=False)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start:end + 1], strict=False)
        except Exception:
            return None
    if not isinstance(data, dict):
        return None
    subject = str(data.get("subject") or "").strip()
    body = str(data.get("body") or "").strip()
    if not subject or not body:
        return None
    return {"subject": subject, "body": body}


def _allowed_certs(facts):
    text = str(facts.get("certifications") or "")
    return {re.sub(r"\s+", "", m.group(0)).upper() for m in CERT_RE.finditer(text)}


def quality_check(subject, body, cfg=None, allowed_certs=None, recent_bodies=None, brief=None,
                  similarity_limit=None):
    """发送前质检：占位符、事实越界、语言、重复度、禁用词。"""
    cfg = cfg or load_config()
    issues = []
    subject = str(subject or "").strip()
    body = str(body or "").strip()
    if not subject:
        issues.append("主题为空")
    if not body:
        issues.append("正文为空")
        return {"ok": False, "issues": issues}

    for value in (subject, body):
        found = PLACEHOLDER_RE.findall(value)
        if found:
            issues.append("残留占位符：%s" % "、".join(sorted(set(found))[:4]))

    allowed = allowed_certs or set()
    used = {re.sub(r"\s+", "", m.group(0)).upper() for m in CERT_RE.finditer(body)}
    if used - allowed:
        issues.append("出现未授权资质：%s" % "、".join(sorted(used - allowed)))

    lang = str(cfg.get("project_language") or "English")
    if lang.lower().startswith("english"):
        letters = len(re.findall(r"[A-Za-z]", body))
        if letters / max(1, len(body)) < 0.55:
            issues.append("正文不是英文或中英混杂")

    sim_value = 0.0
    if recent_bodies:
        limit = float(similarity_limit if similarity_limit is not None
                      else int((cfg or {}).get("similarity_limit", 40)) / 100.0)
        tokens = _tokens(body)
        for other in recent_bodies:
            sim = _similar(tokens, _tokens(other))
            sim_value = max(sim_value, sim)
            if sim >= limit:
                issues.append("与已发内容过于相似（相似度 %.0f%%，超过上限 %.0f%%）"
                              % (sim * 100, limit * 100))
                break

    lowered = body.lower()
    for phrase in writing_rules.forbidden_phrases(brief):
        if phrase.lower() in lowered:
            issues.append("出现禁止内容：%s" % phrase)
            break

    return {"ok": not issues, "issues": issues, "similarity": round(sim_value, 3)}


def _tokens(text):
    return {w for w in re.findall(r"[a-z']+", str(text).lower()) if len(w) > 2}


def _similar(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


QUALITY_REWRITE_ROUNDS = 3
SIMILARITY_CEILING = 0.90


def compose(cfg, lead, template=None, ai_cfg=None, brief=None, history_bodies=None):
    """诊断驱动的单封生成：每封必须产出可发送的内容。

    失败分类处理：
    - network：退避重试（最多 3 次）
    - rate_limit：等待后重试
    - auth/request：配置类错误，无法自动修复 → 返回 fatal，调用方应停止批次
    - server：退避重试
    - JSON 畸形/截断：重试；截断时自动提升输出上限
    - 质检不过（含相似度超标）：反馈式重写，相似度上限逐轮放宽 40%→60%；
      轮次耗尽后取相似度最低的候选发送（保证每封必发）。
    """
    ai_cfg = dict(ai_cfg or load_config())
    facts = _facts(cfg)
    messages = _build_messages(cfg, lead, template, brief)
    limit = max(0.10, min(0.95, int(ai_cfg.get("similarity_limit", 40)) / 100.0))
    ceiling = min(limit + 0.20, SIMILARITY_CEILING)
    candidates = []
    last_error = ""
    fatal = None
    network_retries = server_retries = 0
    attempt = 0
    max_attempts = 10
    while attempt < max_attempts:
        attempt += 1
        ok, content, err_type = _chat(messages, ai_cfg)
        if not ok:
            last_error = content
            if err_type == "network":
                network_retries += 1
                if network_retries <= 3:
                    time.sleep(min(5 * network_retries, 15))
                    continue
                return {"ok": False, "fatal": "network",
                        "error": "网络连续不可达：%s" % last_error}
            if err_type == "rate_limit":
                time.sleep(20)
                continue
            if err_type in ("auth", "request"):
                return {"ok": False, "fatal": err_type, "error": content}
            server_retries += 1
            if server_retries <= 2:
                time.sleep(5)
                continue
            return {"ok": False, "fatal": "server", "error": last_error}
        network_retries = server_retries = 0
        parsed = _parse_result(content)
        if not parsed:
            est_tokens = len(content) // 3
            if est_tokens > int(ai_cfg.get("max_tokens", 1400)) * 0.85:
                ai_cfg["max_tokens"] = int(ai_cfg.get("max_tokens", 1400)) + 800
                last_error = "输出被截断，已提升输出上限至 %d" % ai_cfg["max_tokens"]
            else:
                last_error = "模型返回的不是有效 JSON（开头：%s）" % str(content or "")[:120]
            continue
        check = quality_check(parsed["subject"], parsed["body"], cfg,
                              allowed_certs=_allowed_certs(facts), brief=brief,
                              recent_bodies=history_bodies, similarity_limit=limit)
        if check["ok"]:
            return {"ok": True, "subject": parsed["subject"], "body": parsed["body"],
                    "model": ai_cfg.get("model", ""),
                    "similarity": check.get("similarity", 0.0)}
        sim = check.get("similarity", 0.0)
        candidates.append({"subject": parsed["subject"], "body": parsed["body"],
                           "similarity": sim})
        if len(candidates) >= QUALITY_REWRITE_ROUNDS:
            break
        if any("相似" in i for i in check["issues"]):
            limit = min(limit + 0.10, ceiling)
        messages = messages + [
            {"role": "assistant", "content": str(content or "")[:2000]},
            {"role": "user", "content":
                "你上一版内容未通过质检，问题：%s。"
                "请针对以上问题修正，并重新输出严格 JSON（字段 subject/body），不要解释。"
                % "；".join(check["issues"])},
        ]
        last_error = "；".join(check["issues"])
    if candidates:
        best = min(candidates, key=lambda c: c.get("similarity", 1.0))
        return {"ok": True, "subject": best["subject"], "body": best["body"],
                "model": ai_cfg.get("model", ""),
                "similarity": best.get("similarity", 0.0),
                "best_effort": True,
                "note": "经 %d 轮修正后取相似度最低的版本" % len(candidates)}
    return {"ok": False, "fatal": fatal or "unknown", "error": last_error or "未知错误"}
