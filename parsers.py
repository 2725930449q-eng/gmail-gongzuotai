#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
表格解析：xlsx / csv / txt，只用标准库

xlsx 本质是 zip + XML，用 zipfile + ElementTree 直接读，不需要 openpyxl。
.csv 自动识别 UTF-8 / GBK 编码。
"""

import csv
import io
import re
import zipfile
import xml.etree.ElementTree as ET


# 标准字段 -> 常见列名（中英文）
ALIASES = {
    "company": ["company", "companyname", "公司", "公司名", "公司名称", "企业名称",
                "企业", "客户", "客户名称", "买家", "buyer", "customer",
                "公司名称原表", "匹配企业名称"],
    "contact_name": ["contactname", "contact", "联系人", "姓名", "联系人姓名",
                     "名字", "name", "person", "attn", "fullname"],
    "email": ["email", "mail", "邮箱", "电子邮箱", "邮件", "邮箱地址",
              "电子邮件", "emailaddress", "e-mail"],
    "country": ["country", "国家", "国家和地区", "地区", "市场", "market", "nation",
                "国家地区", "目的国", "所在国家"],
    "product": ["product", "产品", "产品名称", "采购产品", "品类", "产品品类",
                "货物名称", "item", "goods", "主要产品"],
    "your_city": ["yourcity", "产地", "城市", "我方城市", "factorycity"],
    "diff_1": ["diff1", "优势1", "卖点1", "优势一"],
    "diff_2": ["diff2", "优势2", "卖点2", "优势二"],
    "notes": ["notes", "note", "备注", "说明", "remark", "remarks", "comment"],
    # 海关数据专属
    "last_order": ["最近交易日期", "lastorder", "最近交易日"],
    "order_count": ["交易笔数", "ordercount", "交易次数", "交易总量"],
    "order_amount": ["金额合计美元", "金额合计", "orderamount", "采购金额"],
    "suppliers": ["供应商家数", "suppliers", "供应商数量"],
}

REQUIRED = ("email",)

# 列名里包含这些词也认（应付 "emailable first name" 这类带前缀的列）
# 注意：不能放 "email" —— "emailable state" 会误匹配成邮箱列
CONTAINS_RULES = [
    ("fullname", "contact_name"),
    ("firstname", "contact_name"),
    ("lastname", "contact_name"),
    ("companyname", "company"),
    ("country", "country"),
]

EMAIL_SHAPE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _norm(s):
    return re.sub(r"[\s_\-/\\（）()【】\[\]．.]", "", str(s or "")).lower()


_NORM_ALIASES = {f: {_norm(a) for a in al} for f, al in ALIASES.items()}


def map_headers(headers):
    """把表头映射到标准字段，返回 (mapping, unknown)"""
    mapping, unknown = {}, []
    for h in headers:
        key = _norm(h)
        if not key:
            continue
        hit = None
        for field, aliases in _NORM_ALIASES.items():
            if key in aliases:
                hit = field
                break
        if not hit:
            # 第二优先：包含匹配，应付 "emailable first name" 这种带前缀的列
            for token, field in CONTAINS_RULES:
                if token in key:
                    hit = field
                    break
        if hit and hit not in mapping.values():
            mapping[h] = hit
        else:
            unknown.append(h)
    return mapping, unknown


def _strip(tag):
    return tag.rsplit("}", 1)[-1]


def _col_index(ref):
    """'AB12' -> 27"""
    letters = "".join(ch for ch in ref if ch.isalpha())
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def parse_xlsx(raw):
    """返回 list[list[str]]"""
    try:
        z = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise ValueError("这个 .xlsx 文件读不了，可能已损坏或其实是 .xls 格式")

    names = z.namelist()

    shared = []
    if "xl/sharedStrings.xml" in names:
        root = ET.fromstring(z.read("xl/sharedStrings.xml"))
        for si in root:
            if _strip(si.tag) != "si":
                continue
            shared.append("".join(t.text or "" for t in si.iter() if _strip(t.tag) == "t"))

    sheets = sorted(n for n in names
                    if n.startswith("xl/worksheets/") and n.endswith(".xml"))
    if not sheets:
        raise ValueError("这个表格里没有工作表")

    root = ET.fromstring(z.read(sheets[0]))
    rows = []
    for row_el in root.iter():
        if _strip(row_el.tag) != "row":
            continue
        cells, maxi = {}, -1
        for c in row_el:
            if _strip(c.tag) != "c":
                continue
            idx = _col_index(c.get("r", "")) if c.get("r") else len(cells)
            ctype = c.get("t")
            val = ""
            if ctype == "inlineStr":
                is_el = next((x for x in c if _strip(x.tag) == "is"), None)
                if is_el is not None:
                    val = "".join(t.text or "" for t in is_el.iter() if _strip(t.tag) == "t")
            else:
                v = next((x for x in c if _strip(x.tag) == "v"), None)
                if v is not None and v.text is not None:
                    val = v.text
                    if ctype == "s":
                        try:
                            val = shared[int(val)]
                        except (ValueError, IndexError):
                            val = ""
            cells[idx] = str(val).strip()
            maxi = max(maxi, idx)
        if maxi >= 0:
            rows.append([cells.get(i, "") for i in range(maxi + 1)])
    return rows


def _decode(raw):
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030", "big5"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_csv(raw, delimiter=None):
    text = _decode(raw)
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    if delimiter is None:
        # 猜分隔符：逗号 / 制表符 / 分号
        first = next((ln for ln in text.split("\n") if ln.strip()), "")
        counts = {",": first.count(","), "\t": first.count("\t"), ";": first.count(";")}
        delimiter = max(counts, key=counts.get) if max(counts.values()) > 0 else ","

    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    return [[str(x).strip() for x in row] for row in reader]


def parse_file(filename, raw):
    """根据文件名选解析器，返回 list[list[str]]"""
    name = (filename or "").lower()
    if name.endswith(".xlsx") or name.endswith(".xlsm"):
        return parse_xlsx(raw)
    if name.endswith(".xls"):
        raise ValueError("不支持老的 .xls 格式。用 Excel 打开后「另存为」.xlsx 再传")
    if name.endswith((".csv", ".txt", ".tsv")):
        return parse_csv(raw)
    raise ValueError("只支持 .xlsx / .csv / .txt，当前文件是 %s" % (filename or "未知"))


def to_records(rows):
    """
    [[表头],[数据...]] -> 标准化记录

    除了按列名匹配，还处理一种常见情况：
    表头是空的 / 第一列没有名字，但那一列装的全是邮箱（邮箱验证工具导出的格式）。
    """
    rows = [r for r in rows if any(str(c).strip() for c in r)]
    if not rows:
        raise ValueError("文件里没有内容")

    headers = [str(c).strip() for c in rows[0]]
    data = rows[1:]

    # 关键顺序：先判断「第一列是无表头的邮箱列」，再按列名匹配
    # 否则 "emailable state" 这种列会抢走 email 字段
    if data and (not headers or not headers[0]):
        sample = [str(r[0]).strip() for r in data[:8] if r and str(r[0]).strip()]
        if sample and all(EMAIL_SHAPE.match(x) for x in sample):
            if headers:
                headers[0] = "email"
            else:
                headers = ["email"]

    mapping, unknown = map_headers(headers)
    idx_map = {}
    for i, h in enumerate(headers):
        f = mapping.get(h)
        if f:
            idx_map[i] = f

    # 兜底：还没有邮箱列，就找第一列全是邮箱的
    if "email" not in idx_map.values() and data:
        for col in range(min(4, len(headers))):
            sample = [str(r[col]).strip() for r in data[:8] if len(r) > col and str(r[col]).strip()]
            if sample and all(EMAIL_SHAPE.match(x) for x in sample):
                idx_map[col] = "email"
                if not headers[col]:
                    headers[col] = "邮箱"
                unknown = [h for h in unknown if h]
                break

    if "email" not in idx_map.values():
        raise ValueError("没找到邮箱列。表头里需要有 email / 邮箱 / 邮件 这类列名，"
                         "或者第一列直接就是邮箱地址")

    records = []
    for r in data:
        rec = {}
        for i, field in idx_map.items():
            if i < len(r):
                rec[field] = str(r[i]).strip()
        if rec.get("email") or any(v for k, v in rec.items() if k != "email"):
            records.append(rec)

    # 给前端展示用的映射（列名 -> 字段），空表头用「第 N 列」
    show = {}
    for i, field in idx_map.items():
        name = headers[i] if i < len(headers) and headers[i] else "第 %d 列" % (i + 1)
        if name in show:
            name = "%s (%d)" % (name, i + 1)
        show[name] = field

    missing = [f for f in REQUIRED if f not in idx_map.values()]
    return {
        "headers": headers,
        "mapping": show,
        "unknown": unknown,
        "missing": missing,
        "records": records,
        "total": len(records),
    }
