#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""发送快照：每封实际尝试发送的邮件保存一份不可变副本（JSONL 追加）。

不保存 AI 草稿和生成版本，只保存真正发出去（或尝试发出）的那一封，
用于批次详情里回看「当时到底发了什么」。
"""

import json
import threading
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).parent
SNAPSHOT_PATH = BASE / "send_snapshots.jsonl"
_LOCK = threading.RLock()


def configure_path(path):
    global SNAPSHOT_PATH
    SNAPSHOT_PATH = Path(path)
    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def append(record):
    row = dict(record or {})
    row.setdefault("created_at", _now())
    with _LOCK:
        SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with SNAPSHOT_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return row


def _iter():
    if not SNAPSHOT_PATH.exists():
        return
    with SNAPSHOT_PATH.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue


def get(batch_id, lead_id):
    wanted = (str(batch_id), str(lead_id))
    found = None
    for row in _iter():
        if (str(row.get("batch_id")), str(row.get("lead_id"))) == wanted:
            found = row
    return found


def summaries(batch_id):
    """批次内每封邮件的摘要（不含正文），供列表展示。"""
    wanted = str(batch_id)
    out = {}
    for row in _iter():
        if str(row.get("batch_id")) != wanted:
            continue
        out[str(row.get("lead_id"))] = {
            "subject": row.get("subject", ""),
            "status": row.get("status", ""),
            "message_id": row.get("message_id", ""),
            "ai_used": bool(row.get("ai_used")),
            "ai_model": row.get("ai_model", ""),
            "ai_error": row.get("ai_error", ""),
            "structure_name": row.get("structure_name", ""),
        }
    return out


def count_for_batch(batch_id):
    return len(summaries(batch_id))


def all_ai_bodies():
    """本项目全部 AI 生成的正文（按时间顺序），供相似度全历史比对。"""
    out = []
    for row in _iter():
        if row.get("ai_used") and (row.get("body") or "").strip():
            out.append(str(row["body"]))
    return out
