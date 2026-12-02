#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""邮件写作约束：全局默认 + 客户项目覆盖。

约束只有三块，发送时按这三块生成，不需要人工介入：
- structure：框架结构，一行一段，规定邮件必须包含的段落顺序；
- rules：写作规则，语气、长度、格式等硬性要求；
- avoid：禁止出现的内容，既作为模型指令，也可列出短词做强制检查。

项目有两种模式：
- inherit（默认）：全局约束 + 本项目补充，适合大多数客户；
- override：完全使用本项目约束，不再叠加全局。
"""

import copy
import json
import re
import threading
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).parent
RULES_PATH = BASE / "writing_rules.json"
_LOCK = threading.RLock()

FIELDS = ("structure", "rules", "avoid")
MODES = ("inherit", "override")
LIMITS = {"structure": 4000, "rules": 4000, "avoid": 2000}

DEFAULT_GLOBAL = {
    "structure": (
        "1. 开场：一句话说明为什么联系这家公司，结合对方所在国家或经营产品，不寒暄客套。\n"
        "2. 价值段：2-3 句说明我们能提供的产品与匹配点，只使用项目资料中的事实。\n"
        "3. 证明段：只写项目资料里列出的资质或能力；没有就跳过，不要编造。\n"
        "4. 行动段：给一个低门槛的下一步，例如索取目录或报价，只问一个问题。\n"
        "5. 落款：负责人姓名、职位、公司；最后单独一行退订说明。"
    ),
    "rules": (
        "- 语气专业、直接，不用夸张形容词，不使用感叹号。\n"
        "- 每封必须针对该客户的国家或产品写一句个性化内容。\n"
        "- 段落之间空一行，只输出纯文本，不使用 Markdown 或项目符号列表。\n"
        "- 只写项目资料中确认过的事实，不确定的信息一律不写。"
    ),
    "avoid": (
        "- 不要编造客户案例、订单数量或合作品牌\n"
        "- 不要承诺最低价、交期或独家代理\n"
        "- 不要提及项目资料中没有的认证\n"
        "- 不要使用 Dear Sir or Madam 这类群发称呼"
    ),
}

# 带这些词的整句视为「写作要求」，只交给模型，不做字面拦截，避免误伤正常表达。
_INSTRUCTION_RE = re.compile(r"(不要|不得|禁止|避免|切勿|严禁|don't|do not|never|avoid)", re.I)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _empty_project():
    return {"mode": "inherit", "structure": "", "rules": "", "avoid": "", "updated_at": ""}


def _empty():
    return {"version": 1, "global": copy.deepcopy(DEFAULT_GLOBAL), "projects": {}}


def _read(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:
        raise RuntimeError("写作约束文件无法读取，已停止操作：%s" % exc)
    if not isinstance(data, dict):
        return None
    return data


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load():
    data = _read(RULES_PATH)
    if data is None:
        data = _empty()
        _write(RULES_PATH, data)
        return data
    out = _empty()
    glob = data.get("global")
    if isinstance(glob, dict):
        for key in FIELDS:
            if key in glob:
                out["global"][key] = str(glob.get(key) or "")
    projects = data.get("projects")
    if isinstance(projects, dict):
        for pid, item in projects.items():
            if not isinstance(item, dict):
                continue
            row = _empty_project()
            row["mode"] = "override" if item.get("mode") == "override" else "inherit"
            for key in FIELDS:
                row[key] = str(item.get(key) or "")
            row["updated_at"] = str(item.get("updated_at") or "")
            out["projects"][str(pid)] = row
    return out


def _clean_fields(payload, base):
    out = copy.deepcopy(base)
    for key in FIELDS:
        if key in payload:
            out[key] = str(payload.get(key) or "").strip()[:LIMITS[key]]
    return out


def global_rules():
    return copy.deepcopy(_load()["global"])


def project_rules(project_id):
    pid = str(project_id or "")
    if not pid:
        return _empty_project()
    return copy.deepcopy(_load()["projects"].get(pid) or _empty_project())


def effective_brief(project=None):
    """合成最终生效的三块约束，供发送和页面预览共用。"""
    project = project or {}
    pid = str(project.get("id") or "")
    glob = global_rules()
    mine = project_rules(pid)
    mode = mine.get("mode") if mine.get("mode") in MODES else "inherit"
    out = {"mode": mode, "project_id": pid}
    for key in FIELDS:
        gv = str(glob.get(key) or "").strip()
        pv = str(mine.get(key) or "").strip()
        if mode == "override":
            out[key] = pv
        else:
            out[key] = "\n".join(x for x in (gv, pv) if x)
    out["global_empty"] = not any(str(glob.get(k) or "").strip() for k in FIELDS)
    return out


def public_state(project=None):
    project = project or {}
    pid = str(project.get("id") or "")
    mine = project_rules(pid)
    return {
        "global": global_rules(),
        "project": mine,
        "mode": mine.get("mode", "inherit"),
        "effective": effective_brief(project),
        "has_project": bool(pid),
    }


def save_global(payload):
    payload = payload or {}
    with _LOCK:
        data = _load()
        data["global"] = _clean_fields(payload, data["global"])
        data["global"]["updated_at"] = _now()
        _write(RULES_PATH, data)
        return copy.deepcopy(data["global"])


def save_project(project_id, payload):
    pid = str(project_id or "").strip()
    if not pid:
        raise RuntimeError("没有指定客户项目")
    payload = payload or {}
    with _LOCK:
        data = _load()
        row = data["projects"].get(pid) or _empty_project()
        row = _clean_fields(payload, row)
        if payload.get("mode") in MODES:
            row["mode"] = payload["mode"]
        row["updated_at"] = _now()
        data["projects"][pid] = row
        _write(RULES_PATH, data)
        return copy.deepcopy(row)


def forget_project(project_id):
    """删除客户项目时一并清理它的约束。"""
    pid = str(project_id or "")
    with _LOCK:
        data = _load()
        if pid in data["projects"]:
            data["projects"].pop(pid)
            _write(RULES_PATH, data)
            return True
        return False


def forbidden_phrases(brief):
    """从 avoid 中提取需要字面拦截的短词。

    只有「单独一行、长度不超过 12 个字、不含不要/禁止等指令词」才会被硬检查，
    避免把「不要编造订单数量」这类要求误判成禁用词。
    """
    text = str((brief or {}).get("avoid") or "")
    out = []
    for raw in re.split(r"[\r\n]+", text):
        item = raw.strip(" \t-·•*")
        if not item or len(item) > 12:
            continue
        if _INSTRUCTION_RE.search(item):
            continue
        out.append(item)
    return out
