# -*- coding: utf-8 -*-
"""
线索采集：筛选方案、下载账本、目录扫描、xlsx 预览、去重合并
"""
import json
import os
import re
import threading
from datetime import datetime as _dt
import shutil
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).parent
SCHEMES_PATH = BASE / "collect_schemes.json"
LEDGER_PATH = BASE / "collect_ledger.json"
CLASSIFY_PATH = BASE / "collect_classification.json"
_CLASSIFY_LOCK = threading.Lock()
_CLASSIFY_STATE = {
    "running": False, "checked_at": "", "processed": 0,
    "last": None, "error": "",
}

def _default_collect_dir():
    """优先环境变量，其次当前目录，兼容用户早期放在桌面的路径。"""
    candidates = [
        os.environ.get("OUTREACH_COLLECT_DIR", ""),
        r"D:\工作\客户成功资料\内部管理\技能、软件包\迈富时后台采集线索",
        r"C:\Users\27259\Desktop\迈富时后台采集线索",
    ]
    for value in candidates:
        if value and Path(value).exists():
            return Path(value)
    return Path(candidates[1])


DEFAULT_DIR = _default_collect_dir()

# 线索库三层：key -> 子目录名
LAYERS = {"first": "初筛", "second": "采集完", "third": "可复查线索"}

# ---------------- 筛选（去重）运行状态 ----------------
_STATE_LOCK = threading.Lock()
DEDUPE_STATE = {
    "running": False, "phase": "idle",
    "files": 0, "total_files": 0,
    "rows": 0, "companies": 0, "merged": 0,
    "error": "", "started_at": "", "elapsed": 0,
    "last": None,
}


def dedupe_status():
    with _STATE_LOCK:
        return dict(DEDUPE_STATE)


def _set_state(**kw):
    with _STATE_LOCK:
        DEDUPE_STATE.update(kw)



def _read_json(p, default):
    try:
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        pass
    return default


def _write_json(p, data):
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ---------------- 筛选方案 ----------------

def list_schemes(project_id=None):
    """方案归属于客户项目；不传项目时返回全部（仅迁移/内部使用）。"""
    data = _read_json(SCHEMES_PATH, {"schemes": []})
    schemes = data.get("schemes") or []
    wanted = str(project_id or "")
    if wanted:
        schemes = [x for x in schemes if str(x.get("project_id") or "") == wanted]
    return {"schemes": schemes}


def save_scheme(item, project_id=None):
    data = _read_json(SCHEMES_PATH, {"schemes": []})
    schemes = data.get("schemes") or []
    sid = str(item.get("id") or "").strip()
    if not sid:
        sid = "s%d" % (max([int(re.sub(r"\D", "", x.get("id", "0")) or 0) for x in schemes] or [0]) + 1)
        item["id"] = sid
        item["created_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        if project_id:
            item["project_id"] = str(project_id)
    else:
        existing = next((x for x in schemes if x.get("id") == sid), None)
        if existing and project_id and str(existing.get("project_id") or "") not in ("", str(project_id)):
            raise RuntimeError("该采集方案属于其他客户项目，不能跨项目修改")
        if existing and not existing.get("project_id") and project_id:
            item["project_id"] = str(project_id)
    for i, x in enumerate(schemes):
        if x.get("id") == sid:
            schemes[i] = {**x, **item}
            break
    else:
        schemes.append(item)
    data["schemes"] = schemes
    _write_json(SCHEMES_PATH, data)
    return {"ok": True, "scheme": item}


def delete_scheme(sid, project_id=None):
    data = _read_json(SCHEMES_PATH, {"schemes": []})
    kept = []
    for x in (data.get("schemes") or []):
        if x.get("id") != sid:
            kept.append(x)
            continue
        if project_id and str(x.get("project_id") or "") not in ("", str(project_id)):
            raise RuntimeError("该采集方案属于其他客户项目，不能删除")
    data["schemes"] = kept
    _write_json(SCHEMES_PATH, data)
    return {"ok": True}


def purge_project(project_id):
    """删除客户项目时，一并清掉归属它的采集方案。"""
    data = _read_json(SCHEMES_PATH, {"schemes": []})
    kept = [x for x in (data.get("schemes") or [])
            if str(x.get("project_id") or "") != str(project_id)]
    data["schemes"] = kept
    _write_json(SCHEMES_PATH, data)
    return len(kept)


def migrate_scheme_projects(projects):
    """给升级前没有归属的方案分配项目：先按名称包含匹配，匹配不到归默认项目。"""
    if not SCHEMES_PATH.exists():
        return 0
    data = _read_json(SCHEMES_PATH, {"schemes": []})
    schemes = data.get("schemes") or []
    if not projects:
        return 0
    default_id = str(projects[0].get("id") or "")
    moved = 0
    for scheme in schemes:
        if str(scheme.get("project_id") or ""):
            continue
        name = str(scheme.get("name") or "")
        target = ""
        for project in projects:
            pname = str(project.get("name") or "")
            if pname and (pname in name or name in pname):
                target = str(project.get("id") or "")
                break
        scheme["project_id"] = target or default_id
        moved += 1
    if moved:
        data["schemes"] = schemes
        _write_json(SCHEMES_PATH, data)
    return moved


# ---------------- 下载账本 ----------------

def _calc_next_range(total, ranges):
    """按已下载区间算出下一个区间；每次最多 20000 条"""
    if not total:
        return None
    done = set()
    for a, b in ranges or []:
        for i in range(int(a), int(b) + 1, 1):
            done.add(i)
            if len(done) > 300000:
                break
    start = 0
    while start < total:
        if start not in done:
            end = min(start + 19999, total - 1)
            # 找一个真正连续未下载的窗口
            for k in range(start, end + 1):
                if k in done:
                    end = k - 1
                    break
            if end >= start:
                return [start, end]
        start += 20000
    return None


def list_ledger():
    data = _read_json(LEDGER_PATH, {"records": []})
    for r in data.get("records") or []:
        r["next_range"] = _calc_next_range(r.get("total"), r.get("ranges"))
    return data


def ledger_upsert(rec):
    data = list_ledger()
    recs = data.get("records") or []
    key = (str(rec.get("scheme_id") or ""), str(rec.get("total") or ""))
    for i, x in enumerate(recs):
        if (str(x.get("scheme_id") or ""), str(x.get("total") or "")) == key:
            recs[i] = {**x, **rec}
            break
    else:
        recs.append(rec)
    data["records"] = recs
    _write_json(LEDGER_PATH, data)
    return list_ledger()


def ledger_add_range(scheme_id, total, rng, file_name):
    data = list_ledger()
    recs = data.get("records") or []
    for i, x in enumerate(recs):
        if str(x.get("scheme_id")) == str(scheme_id) and int(x.get("total") or 0) == int(total or 0):
            rs = x.get("ranges") or []
            if [int(rng[0]), int(rng[1])] not in rs:
                rs.append([int(rng[0]), int(rng[1])])
            x["ranges"] = sorted(rs)
            files = x.get("files") or []
            if file_name and file_name not in files:
                files.append(file_name)
            x["files"] = files
            x["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            break
    else:
        recs.append({
            "scheme_id": str(scheme_id), "scheme_name": "",
            "total": int(total or 0), "ranges": [[int(rng[0]), int(rng[1])]],
            "files": [file_name] if file_name else [],
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        })
    data["records"] = recs
    _write_json(LEDGER_PATH, data)
    return list_ledger()


# ---------------- 目录扫描 ----------------

def _is_xlsx(p):
    return p.suffix.lower() in (".xlsx", ".xls")


def _file_meta(p):
    st = p.stat()
    return {
        "name": p.name,
        "path": str(p),
        "size": st.st_size,
        "size_h": "%.1f MB" % (st.st_size / 1024 / 1024) if st.st_size > 1024 * 1024
                  else "%.0f KB" % (st.st_size / 1024),
        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
    }


def scan_dir(root=None):
    """返回原始下载目录的文件 + 三层子目录的文件"""
    base = Path(root or DEFAULT_DIR)
    out = {"root": str(base), "exists": base.exists(), "raw": [], "layers": {}}
    if not base.exists():
        return out
    for p in sorted(base.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.is_file() and _is_xlsx(p):
            out["raw"].append(_file_meta(p))
    for key, sub in LAYERS.items():
        d = base / sub
        items = []
        if d.exists():
            for p in sorted(d.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
                if p.is_file() and _is_xlsx(p):
                    items.append(_file_meta(p))
        out["layers"][key] = {"dir": str(d), "exists": d.exists(), "files": items}
    return out


def ensure_layers(root=None):
    base = Path(root or DEFAULT_DIR)
    for sub in LAYERS.values():
        (base / sub).mkdir(parents=True, exist_ok=True)
    return {"ok": True, "root": str(base)}


# ---------------- xlsx 读取 ----------------

def _cell(v):
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d")
    return str(v).strip()


def read_preview(path, limit=60):
    import openpyxl
    p = Path(path)
    if not p.exists():
        return {"error": "文件不存在"}
    wb = openpyxl.load_workbook(p, read_only=False, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = []
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        rows.append([_cell(c) for c in row])
        if i >= limit:
            break
    wb.close()
    head = rows[0] if rows else []
    return {
        "sheet": ws.title,
        "headers": head,
        "rows": rows[1:],
        "shown": len(rows) - 1,
        "total_rows": ws.max_row,
    }


def _find_col(headers, *needles, exclude=None):
    """按列名找一列的索引"""
    for i, h in enumerate(headers):
        name = str(h or "")
        if all(n in name for n in needles) and not (exclude and any(e in name for e in exclude)):
            return i
    return -1


def dedupe_file(src, root=None, name=None):
    """
    按「采购商原始」「采购商本地名」合并重复公司。
    规则：同一个采购商只保留第一条，其余行丢弃；不删任何列。
    备注列记录该采购商一共有多少条贸易记录。
    """
    import openpyxl
    from openpyxl.utils import get_column_letter

    base = Path(root or DEFAULT_DIR)
    src_p = Path(src)
    if not src_p.exists():
        return {"error": "文件不存在"}

    wb = openpyxl.load_workbook(src_p, data_only=True)
    ws = wb[wb.sheetnames[0]]
    all_rows = list(ws.iter_rows(values_only=True))
    if not all_rows:
        wb.close()
        return {"error": "表格是空的"}

    headers = [_cell(c) for c in all_rows[0]]
    data_rows = all_rows[1:]

    i_raw = _find_col(headers, "采购商", exclude=["本地"])
    i_local = _find_col(headers, "采购商", "本地")
    if i_raw < 0 and i_local < 0:
        i_raw = _find_col(headers, "采购商")

    if i_raw < 0 and i_local < 0:
        wb.close()
        return {"error": "找不到「采购商」列，请确认表格结构", "headers": headers}

    def norm(s):
        return re.sub(r"[\s\.,\-_&'\"()（）]+", "", str(s or "").lower())

    seen = {}
    kept = []
    for excel_row, r in enumerate(data_rows, start=2):
        raw = _cell(r[i_raw]) if 0 <= i_raw < len(r) else ""
        loc = _cell(r[i_local]) if 0 <= i_local < len(r) else ""
        company_key = norm(raw) or norm(loc)
        key = company_key or "__blank__%d" % excel_row
        source = "%s#%d" % (src_p.name, excel_row)
        if key in seen:
            seen[key]["count"] += 1
            seen[key]["sources"].append(source)
            continue
        seen[key] = {"count": 1, "row": list(r), "sources": [source], "blank": not company_key}
        kept.append(key)

    # 统计条数与来源位置写进结果表，确保每个合并结果都能回查原始行。
    i_note = _find_col(headers, "备注")
    out_headers = list(headers)
    if i_note < 0:
        out_headers.append("贸易记录数")
        i_note = len(out_headers) - 1
    i_source = _find_col(out_headers, "来源位置")
    if i_source < 0:
        out_headers.append("来源位置")
        i_source = len(out_headers) - 1

    out_wb = openpyxl.Workbook()
    out_ws = out_wb.active
    out_ws.title = ws.title
    out_ws.append(out_headers)
    wb.close()
    for key in kept:
        rec = seen[key]
        row = rec["row"]
        if len(row) < len(out_headers):
            row = list(row) + [""] * (len(out_headers) - len(row))
        row[i_note] = rec["count"]
        row[i_source] = " | ".join(rec["sources"])
        out_ws.append(row)

    for i in range(1, len(out_headers) + 1):
        out_ws.column_dimensions[get_column_letter(i)].width = 18

    stamp = name or (datetime.now().strftime("%Y.%m.%d.%H-%M") + "-筛选")
    dst_dir = base / LAYERS["first"]
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / (stamp if stamp.endswith(".xlsx") else stamp + ".xlsx")
    out_wb.save(dst)

    return {
        "ok": True,
        "src": str(src_p),
        "dst": str(dst),
        "total_rows": len(data_rows),
        "companies": sum(1 for key in kept if not seen[key]["blank"]),
        "blank_rows": sum(1 for key in kept if seen[key]["blank"]),
        "output_rows": len(kept),
        "merged": len(data_rows) - len(kept),
        "headers": out_headers,
    }


def dedupe_batch(paths, root=None, name=None):
    """多个文件依次去重，合并成一个结果"""
    results = []
    for p in paths or []:
        r = dedupe_file(p, root, name)
        results.append(r)
    return {"results": results}


def dedupe_files(paths, root=None, name=None):
    """
    多个 xlsx 合并后整体去重（跨文件也能合掉同一家公司）。
    边读边去重：内存里只保留每家公司的第一行，不累积整份原始数据。
    """
    import openpyxl
    from openpyxl.utils import get_column_letter

    base = Path(root or DEFAULT_DIR)
    headers = None
    seen = {}          # key -> {"count": n, "row": [...]}
    order = []         # 保持首次出现顺序
    used_files = []
    total_rows = 0
    i_raw = i_local = i_note = -1

    _t0 = _dt.now()
    _set_state(running=True, phase="reading", files=0,
               total_files=len(paths or []), rows=0, companies=0,
               merged=0, error="", started_at=_t0.strftime("%H:%M:%S"),
               elapsed=0, last=None)

    def norm(v):
        return re.sub(r"""[\s\.,\-_&'\"()（）]+""", "", str(v or "").lower())

    for _idx, raw in enumerate(paths or []):
        p = Path(raw)
        if not p.exists() or not _is_xlsx(p):
            continue

        try:
            wb = openpyxl.load_workbook(p, read_only=False, data_only=True)
            ws = wb.worksheets[0]
        except Exception:
            continue

        first = True
        for excel_row, r in enumerate(ws.iter_rows(values_only=True), start=1):
            if first:
                first = False
                if headers is None:
                    headers = [_cell(c) for c in r]
                    i_raw = _find_col(headers, "采购商", exclude=["本地"])
                    i_local = _find_col(headers, "采购商", "本地")
                    if i_raw < 0 and i_local < 0:
                        i_raw = _find_col(headers, "采购商")
                    i_note = _find_col(headers, "备注")
                continue

            total_rows += 1
            rawv = _cell(r[i_raw]) if 0 <= i_raw < len(r) else ""
            locv = _cell(r[i_local]) if 0 <= i_local < len(r) else ""
            company_key = norm(rawv) or norm(locv)
            key = company_key or "__blank__%d_%d" % (_idx, excel_row)
            source = "%s#%d" % (p.name, excel_row)
            if key in seen:
                seen[key]["count"] += 1
                seen[key]["sources"].append(source)
            else:
                seen[key] = {"count": 1, "row": list(r), "sources": [source], "blank": not company_key}
                order.append(key)

        wb.close()
        used_files.append(p.name)
        _set_state(files=_idx + 1, rows=total_rows)

    if headers is None or not order:
        _set_state(running=False, phase="error", error="没有读到有效数据")
        return {"error": "没有读到有效数据"}

    if i_raw < 0 and i_local < 0:
        _set_state(running=False, phase="error", error="找不到采购商列")
        return {"error": "找不到「采购商」列", "headers": headers}

    _set_state(phase="deduping", rows=total_rows)
    dup = sum(1 for k in order if seen[k]["count"] > 1)
    dup_rows = sum(seen[k]["count"] - 1 for k in order)
    last_idx = i_note

    # 输出：原来的表头 + 记录数列（如果已有备注列，直接写备注列）
    out_headers = list(headers)
    last_idx = i_note
    if last_idx < 0:
        out_headers.append("贸易记录数")
        last_idx = len(out_headers) - 1
    source_idx = _find_col(out_headers, "来源位置")
    if source_idx < 0:
        out_headers.append("来源位置")
        source_idx = len(out_headers) - 1

    out_wb = openpyxl.Workbook()
    out_ws = out_wb.active
    out_ws.append(out_headers)
    for i in range(1, len(out_headers) + 1):
        out_ws.column_dimensions[get_column_letter(i)].width = 18

    for key in order:
        rec = seen[key]
        row = rec["row"]
        # 补齐长度
        if len(row) < len(out_headers):
            row = list(row) + [None] * (len(out_headers) - len(row))
        row[last_idx] = rec["count"]
        row[source_idx] = " | ".join(rec["sources"])
        out_ws.append(row)

    stamp = name or (_dt.now().strftime("%Y.%m.%d.%H-%M") + "-筛选")
    dst_dir = base / LAYERS["first"]
    dst_dir.mkdir(parents=True, exist_ok=True)
    if not stamp.lower().endswith(".xlsx"):
        stamp += ".xlsx"
    dst = dst_dir / stamp
    out_wb.save(dst)
    out_wb.close()

    _elapsed = (_dt.now() - _t0).total_seconds()
    _result = {
        "ok": True,
        "dst": str(dst),
        "files": used_files,
        "total_rows": total_rows,
        "companies": sum(1 for key in order if not seen[key]["blank"]),
        "blank_rows": sum(1 for key in order if seen[key]["blank"]),
        "output_rows": len(order),
        "merged": dup_rows,
        "dup_companies": dup,
        "elapsed": round(_elapsed, 1),
    }
    _set_state(running=False, phase="done", rows=total_rows,
               companies=len(order), merged=dup_rows,
               elapsed=_elapsed, last=_result)
    return _result



def extract_names(path, limit=None):
    """
    从表格里提取采购商名称（优先「采购商原始」列）。
    去重规则与 dedupe 保持一致：原始名 或 本地名 归一化相同的算同一家，
    避免同一家公司在采集列表里出现两次。
    """
    import openpyxl

    p = Path(path)
    if not p.exists() or not _is_xlsx(p):
        return {"error": "文件不存在或格式不支持"}

    wb = openpyxl.load_workbook(p, read_only=False, data_only=True)
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)

    try:
        first = next(rows)
    except StopIteration:
        wb.close()
        return {"error": "表格是空的"}

    headers = [_cell(c) for c in first]
    i_raw = _find_col(headers, "采购商", exclude=["本地"])
    i_local = _find_col(headers, "采购商", "本地")
    if i_raw < 0:
        i_raw = i_local
    if i_local < 0:
        i_local = i_raw
    if i_raw < 0 and i_local < 0:
        i_raw = _find_col(headers, "采购商")
        i_local = i_raw
    if i_raw < 0 and i_local < 0:
        wb.close()
        return {"error": "找不到采购商列", "headers": headers}

    def norm(v):
        return re.sub(r"""[\s\.,\-_&'\"()（）]+""", "", str(v or "").lower())

    names = []
    items = []
    seen = set()
    dup = 0
    blank_rows = 0
    for excel_row, r in enumerate(rows, start=2):
        if limit is not None and int(limit) > 0 and len(names) >= int(limit):
            break
        rawv = _cell(r[i_raw]) if 0 <= i_raw < len(r) else ""
        locv = _cell(r[i_local]) if 0 <= i_local < len(r) else ""
        key = norm(rawv) or norm(locv)
        if not key:
            blank_rows += 1
            continue
        if key in seen:
            dup += 1
            continue
        seen.add(key)
        name = rawv or locv
        names.append(name)
        items.append({"row": excel_row, "name": name})

    wb.close()
    return {
        "ok": True,
        "file": p.name,
        "column": headers[i_raw] if 0 <= i_raw < len(headers) else "",
        "names": names,
        "items": items,
        "count": len(names),
        "duplicates": dup,
        "blank_rows": blank_rows,
    }


COLLECT_COLUMNS = [
    "采集状态", "匹配企业", "匹配度", "详情页ID",
    "英文标准", "本地标准", "注册地址", "国家地区", "注册日期",
    "企业规模", "电话", "网址", "邮箱", "行业大类", "营业收入",
    "主营代码", "产品和服务", "企业介绍", "业务介绍",
]


def merge_result(source_file, records, root=None, name=None):
    """
    把采集结果 join 回初筛表，并按「有没有邮箱 / 有没有网址」分成三档：
      1) 有邮箱        → 输出到 采集完/     （可直接发信）
      2) 无邮箱有网址   → 输出到 可复查/     （需人工找邮箱）
      3) 无邮箱无网址   → 丢弃，不写入

    每条输出都是「原始列 + 采集列」的完整结构（34 列）。
    """
    import openpyxl
    from openpyxl.utils import get_column_letter

    base = Path(root or DEFAULT_DIR)
    src = Path(source_file)
    if not src.exists():
        return {"error": "初筛表不存在：%s" % src}

    _t0 = _dt.now()
    _set_state(running=True, phase="merging", files=1, total_files=1,
               rows=0, companies=0, merged=0, error="",
               started_at=_t0.strftime("%H:%M:%S"), elapsed=0, last=None)

    wb = openpyxl.load_workbook(src, read_only=False, data_only=True)
    ws = wb.worksheets[0]
    all_rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not all_rows:
        _set_state(running=False, phase="error", error="初筛表是空的")
        return {"error": "初筛表是空的"}

    headers = [_cell(c) for c in all_rows[0]]
    i_raw = _find_col(headers, "采购商", exclude=["本地"])
    i_local = _find_col(headers, "采购商", "本地")
    if i_raw < 0:
        i_raw = i_local

    def norm(v):
        return re.sub(r"""[\s\.,\-_&'\"()（）]+""", "", str(v or "").lower())

    idx = {}
    for rec in records or []:
        nm = _cell(rec.get("采购商名称"))
        if nm:
            idx[norm(nm)] = rec

    out_headers = list(headers)
    for c in COLLECT_COLUMNS:
        if c not in out_headers:
            out_headers.append(c)
    collect_idx = {c: out_headers.index(c) for c in COLLECT_COLUMNS}

    def real(v):
        """判断是否算"有值"：空、--、null、- 都算没有"""
        if v is None:
            return False
        t = str(v).strip()
        return t not in ("", "--", "-", "None", "null", "NULL")

    tier_email = []    # 有邮箱
    tier_web = []      # 无邮箱有网址
    dropped = 0        # 都没有
    not_collected = 0  # 没采集到 / 采集失败
    matched = 0
    collected_ok = 0

    for r in all_rows[1:]:
        rawv = _cell(r[i_raw]) if 0 <= i_raw < len(r) else ""
        locv = _cell(r[i_local]) if 0 <= i_local < len(r) else ""
        key = norm(rawv) or norm(locv)
        rec = idx.get(key)

        row = list(r)
        if len(row) < len(headers):
            row += [None] * (len(headers) - len(row))

        if rec:
            matched += 1
            if str(rec.get("采集状态") or "") == "成功":
                collected_ok += 1
            if len(row) < len(out_headers):
                row += [""] * (len(out_headers) - len(row))
            for c in COLLECT_COLUMNS:
                row[collect_idx[c]] = _cell(rec.get(c, ""))
            email = rec.get("邮箱")
            web = rec.get("网址")
            if real(email):
                tier_email.append(row)
            elif real(web):
                tier_web.append(row)
            else:
                dropped += 1
        else:
            # 没采集到的：没有采集字段，按"都没有"处理但单独计数
            for c in COLLECT_COLUMNS:
                if c not in headers:
                    row.append("未采集" if c == "采集状态" else "")
            not_collected += 1

    def write_sheet(rows, folder_key, suffix):
        if not rows:
            return None
        d = base / LAYERS[folder_key]
        d.mkdir(parents=True, exist_ok=True)
        fn = (name or src.stem) + "-" + suffix + ".xlsx"
        dst = d / fn
        wb2 = openpyxl.Workbook()
        ws2 = wb2.active
        ws2.append(out_headers)
        for i in range(1, len(out_headers) + 1):
            ws2.column_dimensions[get_column_letter(i)].width = 18
        for row in rows:
            ws2.append(row)
        wb2.save(dst)
        wb2.close()
        return str(dst)

    _set_state(phase="writing", rows=len(all_rows) - 1, companies=len(tier_email))
    f_email = write_sheet(tier_email, "second", "有邮箱")
    f_web = write_sheet(tier_web, "third", "无邮箱有网址")

    _elapsed = (_dt.now() - _t0).total_seconds()
    _result = {
        "ok": True,
        "elapsed": round(_elapsed, 1),
        "source": str(src),
        "total_rows": len(all_rows) - 1,
        "collected": len(tier_email) + len(tier_web) + dropped,
        "matched": matched,
        "collected_ok": collected_ok,
        "missing": not_collected,
        "tier_email": len(tier_email),
        "tier_web": len(tier_web),
        "dropped": dropped,
        "not_collected": not_collected,
        "file_email": f_email,
        "file_web": f_web,
        "dst": f_email or f_web,
        "columns": len(out_headers),
    }
    _set_state(running=False, phase="done", rows=len(all_rows) - 1,
               companies=len(tier_email), elapsed=_elapsed, last=_result)
    return _result


def classification_status():
    with _CLASSIFY_LOCK:
        return dict(_CLASSIFY_STATE)


def sync_completed_tasks(api_base="http://127.0.0.1:8787", root=None):
    """把已完成 T 云任务自动分层；按任务 ID 幂等，不触碰邮件发送队列。"""
    from urllib.request import urlopen

    if not _CLASSIFY_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": True, "reason": "分类同步正在执行"}
    try:
        _CLASSIFY_STATE.update(running=True, error="")
        base = Path(root or DEFAULT_DIR)
        with urlopen(api_base.rstrip("/") + "/api/tasks", timeout=5) as resp:
            tasks = json.loads(resp.read().decode("utf-8")).get("tasks") or []
        saved = _read_json(CLASSIFY_PATH, {"tasks": {}})
        done_map = saved.setdefault("tasks", {})
        processed = []
        skipped = []
        errors = []

        for task in tasks:
            tid = str(task.get("id") or "")
            if not tid or task.get("status") != "completed" or tid in done_map:
                continue
            source = str(task.get("source") or "")
            if not source:
                # 旧版手动名单任务没有源表，永远无法 join；记录跳过，避免每轮重复报错。
                done_map[tid] = {"skipped": "旧任务没有初筛表路径，无法分类"}
                _write_json(CLASSIFY_PATH, saved)
                skipped.append({"task_id": tid, "reason": done_map[tid]["skipped"]})
                continue
            try:
                src = Path(source).resolve()
                if not src.is_relative_to(base.resolve()):
                    raise ValueError("初筛表不在采集目录内")
                with urlopen(api_base.rstrip("/") + "/api/tasks/" + tid + "/results", timeout=30) as resp:
                    records = json.loads(resp.read().decode("utf-8")).get("results") or []
                if not records:
                    raise ValueError("任务没有采集结果")
                # 文件名只由初筛表和任务 ID 决定：重试覆盖同一结果，不制造副本。
                name = src.stem + "-" + tid
                result = merge_result(src, records, root=base, name=name)
                if result.get("error"):
                    raise ValueError(result["error"])
                done_map[tid] = {
                    "classified_at": datetime.now().isoformat(timespec="seconds"),
                    "source": str(src), "tier_email": result["tier_email"],
                    "tier_web": result["tier_web"], "dropped": result["dropped"],
                    "file_email": result["file_email"], "file_web": result["file_web"],
                }
                _write_json(CLASSIFY_PATH, saved)
                processed.append(done_map[tid])
            except Exception as exc:
                errors.append({"task_id": tid, "error": str(exc)[:300]})

        _CLASSIFY_STATE.update(
            running=False, checked_at=datetime.now().isoformat(timespec="seconds"),
            processed=len(processed), last=processed[-1] if processed else None,
            error="；".join(x["task_id"] + ": " + x["error"] for x in errors)[:800],
        )
        return {"ok": not errors, "processed": processed, "skipped": skipped, "errors": errors}
    except Exception as exc:
        _CLASSIFY_STATE.update(running=False, error=str(exc)[:500])
        return {"ok": False, "processed": [], "skipped": [], "errors": [{"error": str(exc)[:500]}]}
    finally:
        _CLASSIFY_LOCK.release()


def _read_company_keys(path):
    """从任意表格里尽力提取公司名，返回归一化 key 集合 + 原始名样例"""
    import openpyxl

    p = Path(path)
    if not p.exists() or not _is_xlsx(p):
        return None, []

    wb = openpyxl.load_workbook(p, read_only=False, data_only=True)
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    try:
        first = next(rows)
    except StopIteration:
        wb.close()
        return None, []

    headers = [_cell(c) for c in first]
    candidates = []
    for i, h in enumerate(headers):
        hl = str(h).lower()
        if "采购商" in h or "客户" in h or "公司" in h or "company" in hl or "buyer" in hl:
            candidates.append(i)
    if not candidates:
        candidates = [0, 1] if len(headers) > 1 else [0]

    def norm(v):
        return re.sub(r"""[\s\.,\-_&'\"()（）]+""", "", str(v or "").lower())

    keys = set()
    samples = []
    for r in rows:
        for i in candidates:
            if i >= len(r):
                continue
            v = _cell(r[i])
            if not v:
                continue
            k = norm(v)
            if not k:
                continue
            keys.add(k)
            if len(samples) < 5:
                samples.append(v)
            break

    wb.close()
    return keys, samples


def exclude_leads(source_file, exclude_file, root=None, name=None):
    """
    从初筛表里剔除「已经跑过」的公司，输出新表到 初筛/ 层。
    不修改原文件，生成一份新的（文件名带 -已排除）。
    """
    import openpyxl
    from openpyxl.utils import get_column_letter

    base = Path(root or DEFAULT_DIR)
    src = Path(source_file)
    exc = Path(exclude_file)
    if not src.exists():
        return {"error": "初筛表不存在：%s" % src}
    if not exc.exists():
        return {"error": "排除表不存在：%s" % exc}

    _t0 = _dt.now()
    _set_state(running=True, phase="excluding", rows=0, companies=0,
               error="", started_at=_t0.strftime("%H:%M:%S"), elapsed=0, last=None)

    keys, samples = _read_company_keys(exc)
    if keys is None:
        _set_state(running=False, phase="error", error="排除表读不了")
        return {"error": "排除表读不了：%s" % exc}
    if not keys:
        _set_state(running=False, phase="error", error="排除表里没找到公司名")
        return {"error": "排除表里没找到公司名，检查列名（应含采购商/公司/客户）"}

    wb = openpyxl.load_workbook(src, read_only=False, data_only=True)
    ws = wb.worksheets[0]
    all_rows = list(ws.iter_rows(values_only=True))
    wb.close()
    if not all_rows:
        _set_state(running=False, phase="error", error="初筛表是空的")
        return {"error": "初筛表是空的"}

    headers = [_cell(c) for c in all_rows[0]]
    i_raw = _find_col(headers, "采购商", exclude=["本地"])
    i_local = _find_col(headers, "采购商", "本地")
    if i_raw < 0:
        i_raw = i_local

    def norm(v):
        return re.sub(r"""[\s\.,\-_&'\"()（）]+""", "", str(v or "").lower())

    kept = []
    removed = []
    total = len(all_rows) - 1
    for r in all_rows[1:]:
        rawv = _cell(r[i_raw]) if 0 <= i_raw < len(r) else ""
        locv = _cell(r[i_local]) if 0 <= i_local < len(r) else ""
        k1 = norm(rawv)
        k2 = norm(locv)
        if (k1 and k1 in keys) or (k2 and k2 in keys):
            removed.append(rawv or locv)
            continue
        kept.append(r)

    _set_state(phase="writing", rows=total, companies=len(kept))

    out_wb = openpyxl.Workbook()
    out_ws = out_wb.active
    out_ws.append(headers)
    for i in range(1, len(headers) + 1):
        out_ws.column_dimensions[get_column_letter(i)].width = 18
    for r in kept:
        out_ws.append(list(r))

    stamp = name or (src.stem + "-已排除")
    dst_dir = base / LAYERS["first"]
    dst_dir.mkdir(parents=True, exist_ok=True)
    if not stamp.lower().endswith(".xlsx"):
        stamp += ".xlsx"
    dst = dst_dir / stamp
    out_wb.save(dst)
    out_wb.close()

    _elapsed = (_dt.now() - _t0).total_seconds()
    _result = {
        "ok": True,
        "elapsed": round(_elapsed, 1),
        "dst": str(dst),
        "source": str(src),
        "exclude": str(exc),
        "before": total,
        "after": len(kept),
        "removed": len(removed),
        "exclude_keys": len(keys),
        "samples": samples,
        "removed_samples": removed[:5],
    }
    _set_state(running=False, phase="done", rows=total,
               companies=len(kept), last=_result)
    return _result


def delete_files(paths, root=None):
    """
    线索库文件删除：移到 <采集目录>/_trash/ 下（软删除，可恢复），
    文件名带时间戳前缀避免重名。
    """
    import shutil

    base = Path(root or DEFAULT_DIR)
    # 回收目录放在采集目录内部
    trash = base / "最近删除"
    moved = []
    skipped = []

    for raw in paths or []:
        fp = Path(raw)
        try:
            inside = fp.resolve().is_relative_to(base.resolve())
        except Exception:
            inside = False
        if not inside or not fp.exists() or not fp.is_file():
            skipped.append(fp.name)
            continue
        trash.mkdir(parents=True, exist_ok=True)
        stamp = _dt.now().strftime("%Y%m%d_%H%M%S")
        dst = trash / (stamp + "__" + fp.name)
        n = 1
        while dst.exists():
            dst = trash / (stamp + "_%d__" % n + fp.name)
            n += 1
        try:
            shutil.move(str(fp), str(dst))
            moved.append({"name": fp.name, "trash": dst.name})
        except Exception as e:
            skipped.append("%s(%s)" % (fp.name, e))

    return {"ok": True, "moved": moved, "skipped": skipped, "count": len(moved)}


def read_page(path, offset=0, limit=50, columns=None):
    """
    分页读表格：返回表头 + 指定区间的行 + 总行数。
    columns 可选，指定要返回的列名（前端只展示关键列时用）。
    """
    import openpyxl

    p = Path(path)
    if not p.exists() or not _is_xlsx(p):
        return {"error": "文件不存在或格式不支持"}

    wb = openpyxl.load_workbook(p, read_only=False, data_only=True)
    ws = wb.worksheets[0]

    all_rows = ws.iter_rows(values_only=True)
    try:
        first = next(all_rows)
    except StopIteration:
        wb.close()
        return {"error": "表格是空的"}

    headers = [_cell(c) for c in first]
    total = (ws.max_row or 1) - 1

    keep_idx = list(range(len(headers)))
    if columns:
        keep_idx = [i for i, h in enumerate(headers) if h in columns] or keep_idx

    rows = []
    start = max(0, int(offset))
    end = start + max(1, int(limit))
    for i, r in enumerate(all_rows):
        if i < start:
            continue
        if i >= end:
            break
        rows.append([_cell(r[j]) if j < len(r) else "" for j in keep_idx])

    wb.close()
    return {
        "ok": True,
        "file": p.name,
        "headers": [headers[j] for j in keep_idx],
        "allHeaders": headers,
        "rows": rows,
        "total": total,
        "offset": start,
        "limit": limit,
    }


def read_all_names(path):
    """读整表，返回 [(行号, 公司名)]，用于按勾选行采集"""
    r = extract_names(path)
    if r.get("error"):
        return r
    return r


def read_contacts(path):
    """
    从「采集完」层的 xlsx 里提取可直接发信的联系人。
    返回 merge_collected 能吃的数据格式。
    """
    import openpyxl

    p = Path(path)
    if not p.exists() or not _is_xlsx(p):
        return {"error": "文件不存在或格式不支持"}

    wb = openpyxl.load_workbook(p, read_only=False, data_only=True)
    ws = wb.worksheets[0]
    rows = ws.iter_rows(values_only=True)
    try:
        first = next(rows)
    except StopIteration:
        wb.close()
        return {"error": "表格是空的"}

    headers = [_cell(c) for c in first]

    def col(*names):
        for n in names:
            if n in headers:
                return headers.index(n)
        return -1

    i_mail = col("邮箱")
    i_company = col("匹配企业", "英文标准", "采购商原始", "采购商本地名")
    i_country = col("国家地区")
    i_product = col("产品")
    i_amount = col("金额(美元)")
    i_count = col("贸易记录数")

    if i_mail < 0 or i_company < 0:
        wb.close()
        return {"error": "找不到「邮箱」或「公司名」列", "headers": headers}

    def real(v):
        if v is None:
            return ""
        t = str(v).strip()
        return "" if t in ("", "--", "-", "None", "null") else t

    out = []
    skipped = 0
    for r in rows:
        mail = real(r[i_mail]) if i_mail < len(r) else ""
        name = real(r[i_company]) if i_company < len(r) else ""
        if not mail or not name:
            skipped += 1
            continue
        out.append({
            "采购商名称": name,
            "匹配企业": name,
            "采集状态": "成功",
            "邮箱": mail,
            "国家地区": real(r[i_country]) if 0 <= i_country < len(r) else "",
            "产品": real(r[i_product]) if 0 <= i_product < len(r) else "",
            "订单金额": real(r[i_amount]) if 0 <= i_amount < len(r) else "",
            "订单数": real(r[i_count]) if 0 <= i_count < len(r) else "",
        })

    wb.close()
    return {"ok": True, "contacts": out, "count": len(out), "skipped": skipped,
            "file": p.name}
