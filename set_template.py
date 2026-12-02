#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把写好的文案塞进 config.json，不用手改 JSON。

用法一（推荐，从 txt 文件读）：
    python set_template.py --body 正文.txt --subject 主题.txt

用法二（只改正文）：
    python set_template.py --body 正文.txt

用法三（直接在命令行写短主题）：
    python set_template.py --body 正文.txt --subject "$product supplier for $company"

注意事项：
    - txt 用 UTF-8 或 GBK 保存都行，脚本会自动识别
    - 正文里如果要用英文双引号，直接写就行，脚本会帮你转义
"""

import argparse
import json
import sys
from pathlib import Path

BASE = Path(__file__).parent
CONFIG_PATH = BASE / "config.json"


def read_text(path):
    raw = Path(path).read_bytes()
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    sys.exit("读不了 %s，保存成 UTF-8 再试" % path)


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="把文案写入 config.json")
    ap.add_argument("--body", required=True, help="正文 txt 文件路径")
    ap.add_argument("--subject", help="主题 txt 文件路径，或直接写主题文字")
    args = ap.parse_args()

    if not CONFIG_PATH.exists():
        sys.exit("找不到 config.json")

    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

    body = read_text(args.body).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not body:
        sys.exit("正文是空的")
    cfg["body_template"] = body

    if args.subject:
        p = Path(args.subject)
        subject = (read_text(p) if p.exists() else args.subject)
        subject = subject.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not subject:
            sys.exit("主题是空的")
        cfg["subject_template"] = subject

    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("已写入 config.json")
    print("")
    print("主题：%s" % (cfg.get("subject_template") or "(空)"))
    print("-" * 60)
    print(body)
    print("-" * 60)
    print("")
    print("正文 %d 字 / %d 词" % (len(body), len(body.split())))
    print("下一步：python send_cold_email.py --check")


if __name__ == "__main__":
    main()
