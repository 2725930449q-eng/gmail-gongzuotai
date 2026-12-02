#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
数据层：线索、状态、批次、模板池

文件分工：
    leads.csv           原始线索（含 id 列）
    leads_state.json    每条线索的状态 / 批次 / 发送结果
    batches.json        批次归档，用于"执行结果"页
    templates.json      模板池，发送时轮换
"""

import csv
import re
import io
import json
import threading
import uuid
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).parent
LEADS_PATH = BASE / "leads.csv"
STATE_PATH = BASE / "leads_state.json"
BATCHES_PATH = BASE / "batches.json"
TEMPLATES_PATH = BASE / "templates.json"
CONFIG_PATH = BASE / "config.json"


def configure_data_dir(data_dir):
    """Switch business files to one customer project without touching global config."""
    global LEADS_PATH, STATE_PATH, BATCHES_PATH, TEMPLATES_PATH
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    LEADS_PATH = root / "leads.csv"
    STATE_PATH = root / "leads_state.json"
    BATCHES_PATH = root / "batches.json"
    TEMPLATES_PATH = root / "templates.json"
    return root


LEAD_COLUMNS = ["id", "company", "contact_name", "email", "country",
                "product", "your_city", "last_order", "order_count",
                "order_amount", "suppliers", "diff_1", "diff_2", "notes"]

# 状态流转：raw -> queued -> sent / failed / bounced
STATUS_LABEL = {
    "raw": "未入任务",
    "queued": "待发送",
    "sending": "发送中（待核对）",
    "sent": "发送成功",
    "failed": "发送失败",
    "bounced": "退信",
    "unsubscribed": "已退订",
}

_LOCK = threading.RLock()


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _read_json(path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path, data):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


# ---------------- 线索 ----------------

def load_leads():
    """返回 list[dict]，每个 dict 带 id"""
    if not LEADS_PATH.exists():
        return []
    with LEADS_PATH.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        names = [(x or "").strip() for x in (reader.fieldnames or [])]
        if "email" not in names:
            return []
        rows = []
        for i, row in enumerate(reader, start=1):
            d = {}
            for k, v in row.items():
                d[(k or "").strip()] = (v or "").strip() if isinstance(v, str) else ""
            if not any(d.values()):
                continue
            if not d.get("id"):
                d["id"] = "L%04d" % i
            d["_line"] = i + 1
            rows.append(d)
    return rows


def save_leads(rows):
    with LEADS_PATH.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LEAD_COLUMNS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in LEAD_COLUMNS})


def parse_csv_text(text):
    """解析粘贴进来的 CSV 文本，自动补 id，返回 (rows, skipped)"""
    text = text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text))
    names = [(x or "").strip() for x in (reader.fieldnames or [])]
    if "email" not in names:
        raise ValueError("CSV 里必须有 email 列")

    rows, skipped = [], []
    for i, row in enumerate(reader, start=1):
        d = {}
        for k, v in row.items():
            d[(k or "").strip()] = (v or "").strip() if isinstance(v, str) else ""
        if not any(d.values()):
            continue
        d.pop("_line", None)
        rows.append(d)
    return rows, skipped


def merge_leads(new_rows):
    """
    把新线索并入现有库。
    返回 {"added": n, "duplicate": n, "no_email": n, "rows": [...]}
    """
    with _LOCK:
        existing = load_leads()
        seen = {r["email"].lower() for r in existing if r.get("email")}
        max_id = 0
        for r in existing:
            try:
                max_id = max(max_id, int(str(r.get("id", "L0"))[1:]))
            except ValueError:
                pass

        added, dup, no_email = [], 0, 0
        for row in new_rows:
            email = (row.get("email") or "").strip().lower()
            if not email:
                no_email += 1
                continue
            if email in seen:
                dup += 1
                continue
            seen.add(email)
            max_id += 1
            row["id"] = "L%04d" % max_id
            row["email"] = email
            added.append(row)

        if added:
            save_leads(existing + added)
        return {"added": len(added), "duplicate": dup, "no_email": no_email,
                "total": len(existing) + len(added)}


# ---------------- 每条线索的状态 ----------------

def load_state():
    return _read_json(STATE_PATH, {"leads": {}})


def save_state(st):
    _write_json(STATE_PATH, st)


def patch_config(patch):
    """局部更新 config.json（用于刷新 token 后持久化）"""
    with _LOCK:
        cfg = _read_json(CONFIG_PATH, {})
        cfg.update(patch)
        _write_json(CONFIG_PATH, cfg)


def status_of(state, lead_id):
    rec = state.get("leads", {}).get(lead_id)
    return rec.get("status", "raw") if rec else "raw"


def set_status(lead_id, status, **extra):
    with _LOCK:
        st = load_state()
        rec = st.setdefault("leads", {}).setdefault(lead_id, {})
        rec["status"] = status
        rec.update(extra)
        save_state(st)


def enqueue(ids):
    """把线索标记为待发送"""
    with _LOCK:
        st = load_state()
        n = 0
        for lid in ids:
            rec = st.setdefault("leads", {}).setdefault(lid, {})
            if rec.get("status") in (None, "", "raw"):
                rec["status"] = "queued"
                rec.setdefault("queued_at", _now())
                n += 1
        save_state(st)
        return n


def retry_failed(ids=None):
    """只把发送失败的线索重新入队；退信、发送中和已发送记录不重试。"""
    with _LOCK:
        st = load_state()
        wanted = set(ids or [])
        n = 0
        for lid, rec in st.setdefault("leads", {}).items():
            if rec.get("status") != "failed":
                continue
            if wanted and lid not in wanted:
                continue
            rec["status"] = "queued"
            rec["queued_at"] = _now()
            rec["error"] = ""
            n += 1
        save_state(st)
        return n


def leads_with_meta():
    """线索 + 状态合并成一份给前端用的列表"""
    rows = load_leads()
    st = load_state()
    out = []
    for r in rows:
        rec = st.get("leads", {}).get(r["id"], {})
        item = dict(r)
        item["status"] = rec.get("status", "raw")
        item["batch_id"] = rec.get("batch_id", "")
        item["sent_at"] = rec.get("sent_at", "")
        item["error"] = rec.get("error", "")
        item["template_id"] = rec.get("template_id", "")
        item["account_id"] = rec.get("account_id", "")
        item["account_label"] = rec.get("account_label", "")
        item["sender_email"] = rec.get("sender_email", "")
        out.append(item)
    return out


def counts():
    items = leads_with_meta()
    c = {"total": len(items), "raw": 0, "queued": 0, "sending": 0,
         "sent": 0, "failed": 0, "bounced": 0, "unsubscribed": 0}
    for it in items:
        s = it.get("status", "raw")
        if s in c:
            c[s] += 1
        else:
            c["raw"] += 1
    return c


# ---------------- 批次 ----------------

def load_batches():
    return _read_json(BATCHES_PATH, {"batches": []})


def save_batches(data):
    _write_json(BATCHES_PATH, data)


def new_batch(total, **meta):
    bid = "B" + datetime.now().strftime("%Y%m%d%H%M%S")
    with _LOCK:
        data = load_batches()
        batch = {
            "id": bid,
            "started_at": _now(),
            "finished_at": "",
            "status": "running",
            "total": total,
            "ok": 0,
            "failed": 0,
            "bounced": 0,
        }
        for key, value in meta.items():
            if key not in batch and isinstance(key, str):
                batch[key] = value
        data["batches"].insert(0, batch)
        save_batches(data)
    return bid


def update_batch(bid, **fields):
    with _LOCK:
        data = load_batches()
        for b in data["batches"]:
            if b["id"] == bid:
                b.update(fields)
                break
        save_batches(data)


def batch_detail(bid):
    data = load_batches()
    target = None
    for b in data["batches"]:
        if b["id"] == bid:
            target = b
            break
    if not target:
        return None
    items = [x for x in leads_with_meta() if x.get("batch_id") == bid]
    return {"batch": target, "leads": items}


def list_batches():
    return load_batches()["batches"]


# ---------------- 模板池 ----------------

def load_templates():
    data = _read_json(TEMPLATES_PATH, {"templates": [], "strategy": "rotate"})
    if not data.get("templates") and CONFIG_PATH.exists():
        # 兼容旧版：把 config.json 里的单模板迁移过来
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            body = (cfg.get("body_template") or "").strip()
            if body:
                data["templates"] = [{
                    "id": "T" + uuid.uuid4().hex[:6],
                    "name": "默认模板",
                    "subject": cfg.get("subject_template", "") or "",
                    "body": body,
                    "enabled": True,
                }]
                save_templates(data)
        except Exception:
            pass
    return data


def save_templates(data):
    _write_json(TEMPLATES_PATH, data)


def enabled_templates():
    data = load_templates()
    return [t for t in data.get("templates", []) if t.get("enabled", True) and t.get("body", "").strip()]


def pick_template(index):
    """按顺序轮换，让相邻两封不会用同一个模板"""
    pool = enabled_templates()
    if not pool:
        return None
    return pool[index % len(pool)]


FREE_DOMAINS = {
    "gmail.com", "hotmail.com", "outlook.com", "yahoo.com", "yahoo.com.br",
    "yahoo.es", "hotmail.es", "live.com", "msn.com", "qq.com", "163.com",
    "126.com", "sina.com", "mail.ru", "yandex.ru", "aol.com", "icloud.com",
    "me.com", "gmx.de", "web.de", "gmx.net", "proton.me", "zoho.com",
    "terra.com.br", "uol.com.br", "bol.com.br", "live.cn", "foxmail.com",
}

_SUFFIX = ("incorporated", "inc", "llc", "ltd", "limited", "corp",
           "corporation", "gmbh", "srl", "ltda", "cia", "sa", "co")


def _norm_name(name):
    """公司名归一化，用于匹配：去空格符号 + 去常见后缀"""
    n = str(name or "").lower()
    n = re.sub(r"""[\s\.,\-_&'\"()（）]+""", "", n)
    for s in _SUFFIX:
        if n.endswith(s) and len(n) > len(s) + 2:
            return n[:-len(s)]
    return n


def free_email_leads():
    """邮箱是免费邮箱、且有公司名的线索"""
    out = []
    for l in load_leads():
        em = (l.get("email") or "").strip().lower()
        if "@" not in em:
            continue
        if em.split("@")[-1] in FREE_DOMAINS and (l.get("company") or "").strip():
            out.append({"id": l["id"], "company": l["company"], "email": l["email"]})
    return out


def merge_collected(records, enqueue_new=True):
    """
    把采集结果写回线索表。
    按公司名匹配：已有记录只补空缺字段，不覆盖；没匹配到的新增一条。
    """
    with _LOCK:
        leads = load_leads()
        st = load_state()
        idx = {}
        for l in leads:
            k = _norm_name(l.get("company"))
            if k:
                idx[k] = l

        added = updated = skipped = 0
        detail = []
        used_ids = [int(x["id"][1:]) for x in leads if str(x.get("id", ""))[1:].isdigit()]
        next_num = (max(used_ids) if used_ids else 0) + 1

        for r in records or []:
            if str(r.get("采集状态") or "") != "成功":
                skipped += 1
                continue
            name = str(r.get("匹配企业") or r.get("采购商名称") or "").strip()
            if not name:
                skipped += 1
                continue
            mail = str(r.get("邮箱") or "").strip()
            fields = {
                "country": str(r.get("国家地区") or "").strip(),
                "product": str(r.get("产品") or "").strip(),
                "order_amount": str(r.get("订单金额") or "").strip(),
                "order_count": str(r.get("订单数") or "").strip(),
            }
            k = _norm_name(name)
            hit = idx.get(k)

            if hit is not None:
                changed = False
                if mail and not (hit.get("email") or "").strip():
                    hit["email"] = mail
                    changed = True
                for field, value in fields.items():
                    if value and not (hit.get(field) or "").strip():
                        hit[field] = value
                        changed = True
                if changed:
                    updated += 1
                    detail.append({"company": name, "action": "updated", "email": mail})
                else:
                    skipped += 1
                    detail.append({"company": name, "action": "skipped", "email": mail})
            else:
                if not mail:
                    skipped += 1
                    detail.append({"company": name, "action": "no-email", "email": ""})
                    continue
                lid = "L%04d" % next_num
                next_num += 1
                row = {c: "" for c in LEAD_COLUMNS}
                row.update({"id": lid, "company": name, "email": mail, **fields})
                extra = str(r.get("行业大类") or "").strip()
                scale = str(r.get("企业规模") or "").strip()
                note = " / ".join([x for x in (extra, scale) if x])
                if note:
                    row["notes"] = "采集：" + note
                leads.append(row)
                idx[k] = row
                st["leads"][lid] = {"status": "queued" if enqueue_new else "raw"}
                added += 1
                detail.append({"company": name, "action": "added", "email": mail})

        save_leads(leads)
        save_state(st)
        return {"added": added, "updated": updated, "skipped": skipped, "detail": detail[:60]}
