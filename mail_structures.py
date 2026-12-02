#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""邮件结构库：每个客户项目独立一套可切换的邮件框架。

- 每套结构 = 名称 + 适用说明 + 结构内容（一行一段）；
- 项目固定使用「当前激活」的那套结构，可随时切换，只影响后续批次；
- 新项目自动内置经典框架；删除激活结构时自动回退到第一套。

函数都接收项目数据目录路径，避免与 customer_projects 产生循环依赖。
"""

import copy
import json
import re
import threading
import uuid
from datetime import datetime
from pathlib import Path

_LOCK = threading.RLock()

FIELDS = ("name", "description", "structure")
NAME_LIMIT = 40
DESC_LIMIT = 120
STRUCTURE_LIMIT = 4000

BUILTINS = (
    {
        "name": "通用骨架",
        "description": "稳妥的首次开发信结构，适合大多数场景",
        "structure": (
            "1. 开场：一句话说明为什么联系这家公司，结合对方所在国家或经营产品，不寒暄客套。\n"
            "2. 价值段：2-3 句说明我们能提供的产品与匹配点，只使用项目资料中的事实。\n"
            "3. 证明段：只写项目资料里列出的资质或能力；没有就跳过，不要编造。\n"
            "4. 行动段：给一个低门槛的下一步，例如索取目录或报价，只问一个问题。\n"
            "5. 落款：负责人姓名、职位、公司；最后单独一行退订说明。"
        ),
    },
    {
        "name": "痛点切入",
        "description": "先戳客户市场的采购痛点，再给对应能力",
        "structure": (
            "1. 开场：点出该客户所在市场或产品线的一个具体采购痛点（结合客户国家、产品），"
            "一句话，不指责、不夸张。\n"
            "2. 共鸣段：一两句描述这个痛点的一般性后果（如交期不稳、品质波动、成本压力），"
            "只做行业通用陈述，不编造客户内部信息。\n"
            "3. 方案段：说明我们如何解决这个痛点，只使用项目资料中的事实。\n"
            "4. 证明段：只写项目资料列出的资质或优势；没有就跳过。\n"
            "5. 行动段：低门槛的下一步（例如发对应产品线的目录或报价），只问一个问题。\n"
            "6. 落款：负责人姓名、职位、公司；最后单独一行退订说明。"
        ),
    },
    {
        "name": "资质背书",
        "description": "认证与产能先行，适合对供应商资质敏感的市场",
        "structure": (
            "1. 开场：一句话表明身份和来意（我们是谁、做什么、为什么找他们）。\n"
            "2. 资质段：优先展示项目资料中最硬的 1-2 项资质或能力（认证、标准、产能）；"
            "没有资质就写产能或工艺事实，不编造。\n"
            "3. 匹配段：结合客户国家或产品，说明我们能对接的具体点。\n"
            "4. 行动段：邀请对方索取资质文件或样品政策，只问一个问题。\n"
            "5. 落款：负责人姓名、职位、公司；最后单独一行退订说明。"
        ),
    },
    {
        "name": "订单切入",
        "description": "从客户的采购方向直接说匹配，适合海关数据开发",
        "structure": (
            "1. 开场：结合线索中已有的国家、产品等字段说明为什么找他，"
            "只使用线索里实际存在的信息，不编造数量和客户内部细节。\n"
            "2. 匹配段：说明我们供应的产品与客户采购方向的对应关系，只使用项目资料事实。\n"
            "3. 优势段：用 1-2 句给出最相关的优势（产能、交期稳定性、认证等事实），不承诺最低价。\n"
            "4. 行动段：请对方确认当前是否在寻源或能否提供规格单，只问一个问题。\n"
            "5. 落款：负责人姓名、职位、公司；最后单独一行退订说明。"
        ),
    },
    {
        "name": "简短直给",
        "description": "三句话说完的极简首触，适合防拉黑的首次触达",
        "structure": (
            "1. 第一句：我们是谁、供应什么（项目资料事实）。\n"
            "2. 第二句：为什么找你（客户国家或产品匹配点）。\n"
            "3. 第三句：一个明确的下一步（要目录、报价或规格单）。\n"
            "4. 落款：姓名、公司；最后单独一行退订说明。\n"
            "全文保持极简，不写与上述无关的内容。"
        ),
    },
)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _file(dir_path):
    return Path(dir_path) / "structures.json"


def _read(dir_path):
    try:
        data = json.loads(_file(dir_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except Exception as exc:
        raise RuntimeError("结构库文件无法读取，已停止操作：%s" % exc)
    if not isinstance(data, dict):
        return None
    items = data.get("items")
    return data if isinstance(items, list) else None


def _write(dir_path, data):
    path = _file(dir_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def ensure_builtins(dir_path):
    """项目首次使用时内置经典框架；已有文件不动，保护用户修改。"""
    with _LOCK:
        if _read(dir_path) is not None:
            return False
        items = []
        for idx, b in enumerate(BUILTINS):
            items.append({
                "id": "S%03d" % (idx + 1),
                "name": b["name"],
                "description": b["description"],
                "structure": b["structure"],
                "builtin": True,
                "created_at": _now(),
                "updated_at": _now(),
            })
        _write(dir_path, {"version": 1, "active_id": items[0]["id"], "items": items})
        return True


def load(dir_path):
    with _LOCK:
        ensure_builtins(dir_path)
        return copy.deepcopy(_read(dir_path))


def items(dir_path):
    return load(dir_path)["items"]


def active(dir_path):
    data = load(dir_path)
    wanted = str(data.get("active_id") or "")
    for item in data["items"]:
        if item.get("id") == wanted:
            return copy.deepcopy(item)
    return copy.deepcopy(data["items"][0]) if data["items"] else None


def public_state(dir_path):
    data = load(dir_path)
    current = active(dir_path)
    return {
        "active_id": current.get("id", "") if current else "",
        "active_name": current.get("name", "") if current else "",
        "items": data["items"],
    }


def _clean(payload, base):
    out = copy.deepcopy(base or {})
    out["name"] = str(payload.get("name") or out.get("name") or "").strip()[:NAME_LIMIT]
    out["description"] = str(payload.get("description") or out.get("description") or "").strip()[:DESC_LIMIT]
    out["structure"] = str(payload.get("structure") or out.get("structure") or "").strip()[:STRUCTURE_LIMIT]
    if not out["name"]:
        raise RuntimeError("请填写结构名称")
    if not out["structure"]:
        raise RuntimeError("请填写结构内容（一行一段）")
    return out


def save_item(dir_path, payload):
    payload = payload or {}
    with _LOCK:
        data = load(dir_path)
        sid = str(payload.get("id") or "").strip()
        item = None
        if sid:
            item = next((x for x in data["items"] if x.get("id") == sid), None)
            if not item:
                raise RuntimeError("要编辑的邮件结构不存在")
        is_new = item is None
        if is_new:
            item = {"id": "S" + uuid.uuid4().hex[:8], "builtin": False,
                    "created_at": _now()}
        item = _clean(payload, item)
        item["updated_at"] = _now()
        if is_new:
            data["items"].append(item)
        else:
            data["items"] = [item if x.get("id") == sid else x for x in data["items"]]
        if not data.get("active_id"):
            data["active_id"] = item["id"]
        _write(dir_path, data)
        return copy.deepcopy(item)


def activate(dir_path, sid):
    with _LOCK:
        data = load(dir_path)
        wanted = str(sid or "").strip()
        if not any(x.get("id") == wanted for x in data["items"]):
            raise RuntimeError("要启用的邮件结构不存在")
        data["active_id"] = wanted
        _write(dir_path, data)
        return copy.deepcopy(next(x for x in data["items"] if x.get("id") == wanted))


def delete_item(dir_path, sid):
    with _LOCK:
        data = load(dir_path)
        wanted = str(sid or "").strip()
        kept = [x for x in data["items"] if x.get("id") != wanted]
        if len(kept) == len(data["items"]):
            raise RuntimeError("要删除的邮件结构不存在")
        if len(kept) == 0:
            raise RuntimeError("至少保留一套邮件结构")
        data["items"] = kept
        if data.get("active_id") == wanted:
            data["active_id"] = kept[0]["id"]
        _write(dir_path, data)
        return data["active_id"]
