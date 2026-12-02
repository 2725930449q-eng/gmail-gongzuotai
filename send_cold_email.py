#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gmail 冷邮件批量发送脚本

只管发，文案你自己填在 config.json 里。

命令：
    python send_cold_email.py --check     检查名单和配置，不发信
    python send_cold_email.py --dry-run   预览邮件，不发信
    python send_cold_email.py             真发，需要输入 yes 确认

模板里两种特殊写法：
    $company     从 leads.csv 取对应列的值
    {Hi|Hello}   随机挑一个，用来打散内容

设计原则：
    - 真发前必须手动输入 yes
    - 每天限量，配额用完自动停
    - 随机间隔，避免固定节奏
    - 断点续传，发过的不重发
    - 同一公司只发一封（可关）
"""

import argparse
import csv
import json
import os
import random
import re
import smtplib
import socket
import ssl
import sys
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from pathlib import Path
from string import Template

BASE = Path(__file__).parent
CONFIG_PATH = BASE / "config.json"
LEADS_PATH = BASE / "leads.csv"
LOG_PATH = BASE / "sent_log.csv"

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
SPIN_RE = re.compile(r"\{[^{}]*\}")
VAR_RE = re.compile(r"\$([a-zA-Z_][a-zA-Z0-9_]*)")
# 花括号变量：{first_name}。带竖线的 {Hi|Hello} 是随机变体，不会被当成变量
BRACE_VAR_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
# 任意花括号内容（含中文），用来抓 {品类} 这种非法占位符。排除带竖线的随机变体
ANY_BRACE_RE = re.compile(r"\{([^{}|]+)\}")
# 中文方括号占位符，如 【具体品类】
CN_SQUARE_RE = re.compile(r"【([^】]{1,20})】")
LOG_FIELDS = ["timestamp", "email", "company", "status", "error",
              "account_id", "account_label", "sender_email"]
LOG_LOCK = threading.RLock()


def configure_log_path(path):
    global LOG_PATH
    LOG_PATH = Path(path)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    return LOG_PATH


def extract_vars(text):
    """
    把 $var 和 {var} 两种写法的变量都抽出来。
    同时把中文的 {品类} 也抓进来，这样拼错/写中文的占位符能被检测到，
    不会原样发给客户。
    """
    t = text or ""
    found = set(VAR_RE.findall(t)) | set(BRACE_VAR_RE.findall(t))
    found |= {m.strip() for m in ANY_BRACE_RE.findall(t) if m.strip()}
    return found


def extract_cn_placeholders(text):
    """中文方括号里、看起来像占位符的内容（如 【具体品类】）"""
    return [m.strip() for m in CN_SQUARE_RE.findall(text or "") if m.strip()]

# 这几个变量如果模板里用了，名单对应列就不能空
CHECK_IF_USED = ("company", "product", "country")

# 这些是固定内容，不算个性化，判断"内容雷同"时要排除
NON_PERSONAL_VARS = {"signature", "unsubscribe_line", "company_name",
                     "sender_name", "advantages_block", "notes"}
PERSONAL_VARS = {"company", "first_name", "contact_name", "country", "product"}


def out(msg=""):
    print(msg, flush=True)


def die(msg):
    out("")
    out("[停止] " + msg)
    sys.exit(1)


def recvall(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("SOCKS5 连接被中断")
        buf += chunk
    return buf


def socks5_connect(host, port, proxy_host, proxy_port, timeout=30):
    """通过 SOCKS5 代理连目标。国内直连 Gmail 不通，只能走代理"""
    s = socket.create_connection((proxy_host, int(proxy_port)), timeout)
    s.settimeout(timeout)
    try:
        s.sendall(b"\x05\x01\x00")                # 只支持无密码认证
        if recvall(s, 2) != b"\x05\x00":
            raise OSError("代理要求密码认证，请在代理软件里关掉")
        hb = host.encode("idna")
        req = b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + int(port).to_bytes(2, "big")
        s.sendall(req)
        head = recvall(s, 4)
        if head[1] != 0:
            raise OSError("代理连不上目标，错误码 %d" % head[1])
        atyp = head[3]
        if atyp == 1:
            recvall(s, 6)
        elif atyp == 3:
            recvall(s, recvall(s, 1)[0] + 2)
        elif atyp == 4:
            recvall(s, 18)
        return s
    except Exception:
        s.close()
        raise


class SocksSMTP_SSL(smtplib.SMTP_SSL):
    """走 SOCKS5 的 SMTP_SSL"""

    def __init__(self, host="", port=0, proxy=None, **kw):
        self._proxy = proxy
        super().__init__(host, port, **kw)

    def _get_socket(self, host, port, timeout):
        if not self._proxy:
            return super()._get_socket(host, port, timeout)
        sock = socks5_connect(host, port, self._proxy[0], self._proxy[1], timeout or 30)
        return self.context.wrap_socket(sock, server_hostname=host)


def proxy_of(cfg):
    p = cfg.get("proxy") or {}
    if p.get("enabled") and p.get("host"):
        return (str(p["host"]).strip(), int(p.get("port", 7890)))
    return None


def make_smtp(cfg):
    context = ssl.create_default_context()
    return SocksSMTP_SSL(cfg.get("smtp_host", "smtp.gmail.com"),
                         int(cfg.get("smtp_port", 465)),
                         proxy=proxy_of(cfg), context=context, timeout=30)


def parse_spintax(text):
    """把 {a|b|c} 换成随机一个选项，支持嵌套"""
    for _ in range(20):
        if "{" not in text:
            break
        changed = [False]

        def pick(m):
            inner = m.group(0)[1:-1]
            if "|" not in inner:
                return m.group(0)          # 没有分隔符就原样保留
            changed[0] = True
            return random.choice(inner.split("|"))

        new = SPIN_RE.sub(pick, text)
        if not changed[0]:
            break
        text = new
    return text


def load_config():
    if not CONFIG_PATH.exists():
        die("找不到 config.json")
    with CONFIG_PATH.open(encoding="utf-8") as f:
        try:
            cfg = json.load(f)
        except json.JSONDecodeError as e:
            die("config.json 格式错误（常见原因：正文里带英文双引号没转义）：%s" % e)
    if os.environ.get("GMAIL_APP_PASSWORD"):
        cfg["app_password"] = os.environ["GMAIL_APP_PASSWORD"]
    return cfg


def load_leads():
    if not LEADS_PATH.exists():
        die("找不到 leads.csv")
    rows = []
    with LEADS_PATH.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            die("leads.csv 是空文件")
        names = {(x or "").strip() for x in reader.fieldnames}
        if "email" not in names:
            die("leads.csv 缺少 email 列")
        for i, row in enumerate(reader, start=2):
            clean = {(k or "").strip(): (v or "").strip() for k, v in row.items()}
            clean["_line"] = i
            rows.append(clean)
    return rows


def load_log():
    if not LOG_PATH.exists():
        return []
    with LOG_PATH.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def _ensure_log_schema():
    """旧日志首次追加时补列，历史记录原样保留。"""
    if not LOG_PATH.exists():
        return
    with LOG_PATH.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        headers = [(x or "").strip() for x in (reader.fieldnames or [])]
        if headers == LOG_FIELDS:
            return
        rows = list(reader)
    tmp = LOG_PATH.with_suffix(LOG_PATH.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=LOG_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in LOG_FIELDS})
    tmp.replace(LOG_PATH)


def append_log(email, company, status, error="", account=None):
    account = account or {}
    with LOG_LOCK:
        _ensure_log_schema()
        new_file = not LOG_PATH.exists()
        with LOG_PATH.open("a", encoding="utf-8", newline="") as f:
            w = csv.DictWriter(f, fieldnames=LOG_FIELDS)
            if new_file:
                w.writeheader()
            w.writerow({
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "email": email,
                "company": company,
                "status": status,
                "error": str(error)[:300],
                "account_id": str(account.get("id", ""))[:64],
                "account_label": str(account.get("label", ""))[:120],
                "sender_email": str(account.get("sender_email", ""))[:254],
            })


def sent_today(log_rows):
    today = datetime.now().strftime("%Y-%m-%d")
    return sum(1 for r in log_rows
               if r.get("status") == "sent" and str(r.get("timestamp", "")).startswith(today))


def sent_emails(log_rows):
    return {str(r.get("email", "")).lower() for r in log_rows if r.get("status") == "sent"}


def template_text(cfg):
    return (cfg.get("subject_template", "") or "") + "\n" + (cfg.get("body_template", "") or "")


def used_vars(cfg):
    return set(VAR_RE.findall(template_text(cfg)))


def has_spintax(cfg):
    for m in SPIN_RE.finditer(template_text(cfg)):
        if "|" in m.group(0):
            return True
    return False


def personal_vars(cfg):
    return used_vars(cfg) - NON_PERSONAL_VARS


def unknown_vars(cfg):
    """模板里写了但系统不认识的变量，比如把 $company 拼成 $Comapny"""
    known = set(build_vars(cfg, {}).keys())
    return sorted(used_vars(cfg) - known)


def build_vars(cfg, lead):
    contact = lead.get("contact_name", "").strip()
    first_name = contact.split()[0] if contact else "there"

    advs = [x.strip() for x in (lead.get("diff_1", ""), lead.get("diff_2", "")) if x and x.strip()]
    advantages_block = ""
    if advs:
        advantages_block = "\n" + "\n".join("- " + a for a in advs)

    return {
        "company": lead.get("company", ""),
        "first_name": first_name,
        "contact_name": contact,
        "country": lead.get("country", ""),
        "product": lead.get("product", ""),
        "your_city": lead.get("your_city", "").strip() or cfg.get("your_city", ""),
        "diff_1": lead.get("diff_1", ""),
        "diff_2": lead.get("diff_2", ""),
        "advantages_block": advantages_block,
        "notes": lead.get("notes", ""),
        "signature": cfg.get("signature", ""),
        "unsubscribe_line": cfg.get("unsubscribe_line", ""),
        "company_name": cfg.get("company_name", ""),
        "sender_name": cfg.get("sender_name", ""),
    }


def missing_fields(cfg, lead):
    """模板实际用到了哪些列，就检查哪些列不能空"""
    v = build_vars(cfg, lead)
    need = used_vars(cfg) & set(CHECK_IF_USED)
    return sorted(k for k in need if not str(v.get(k, "")).strip())


def render(cfg, lead):
    subject_raw = cfg.get("subject_template", "") or ""
    body_raw = cfg.get("body_template", "") or ""
    if not body_raw.strip():
        die("config.json 里的 body_template 是空的。把写好的正文粘进去再跑。")

    v = build_vars(cfg, lead)
    subject = Template(parse_spintax(subject_raw)).safe_substitute(**v)
    body = Template(parse_spintax(body_raw)).safe_substitute(**v)
    return subject.strip(), body.strip()


def build_queue(cfg, leads, done):
    """返回 (待发列表, 各类问题清单)"""
    queue = []
    invalid, dup_email, skipped_var, skipped_company = [], [], [], []
    seen_email, seen_company = set(), set()
    dedupe_company = bool(cfg.get("dedupe_by_company", True))

    for lead in leads:
        addr = lead.get("email", "").strip().lower()
        if not addr:
            invalid.append((lead, "邮箱为空"))
            continue
        if not EMAIL_RE.match(addr):
            invalid.append((lead, "邮箱格式不对"))
            continue
        if addr in seen_email:
            dup_email.append(lead)
            continue
        seen_email.add(addr)
        if addr in done:
            continue

        miss = missing_fields(cfg, lead)
        if miss:
            skipped_var.append((lead, miss))
            continue

        ckey = lead.get("company", "").strip().lower()
        if dedupe_company and ckey:
            if ckey in seen_company:
                skipped_company.append(lead)
                continue
            seen_company.add(ckey)

        queue.append(lead)

    return queue, invalid, dup_email, skipped_var, skipped_company


def cmd_check(cfg, leads):
    problems = []
    warn = []

    out("=" * 64)
    out("配置")
    out("=" * 64)

    sender = cfg.get("sender_email", "")
    if not EMAIL_RE.match(sender):
        problems.append("sender_email 格式不对：%r" % sender)
    if not cfg.get("app_password"):
        problems.append("app_password 为空，填 16 位应用专用密码，或设环境变量 GMAIL_APP_PASSWORD")
    if not (cfg.get("body_template") or "").strip():
        problems.append("body_template 为空，正文还没填")
    unk = unknown_vars(cfg)
    if unk:
        problems.append("模板里有拼错或不认识的变量：%s —— 会原样出现在信里"
                        % ", ".join("$" + x for x in unk))

    out("发件人      %s <%s>" % (cfg.get("sender_name", ""), sender))
    out("每日上限    %d 封" % int(cfg.get("daily_limit", 25)))
    out("发送间隔    %d-%d 秒" % (int(cfg.get("min_delay_seconds", 60)),
                                  int(cfg.get("max_delay_seconds", 180))))
    out("同公司去重  %s" % ("开" if cfg.get("dedupe_by_company", True) else "关"))

    # 模板个性化程度
    uv = used_vars(cfg)
    pv = personal_vars(cfg)
    spin = has_spintax(cfg)
    out("")
    out("个性化变量  ：%s" % (", ".join("$" + x for x in sorted(pv)) if pv else "无"))
    fixed = sorted(uv - pv)
    if fixed:
        out("固定变量    ：%s" % ", ".join("$" + x for x in fixed))
    out("随机变体    ：%s" % ("有" if spin else "无"))

    if not pv and not spin:
        warn.append("模板里既没有个性化变量也没有 {a|b} 变体，"
                    "所有人收到的正文完全相同 —— 容易被判群发，也几乎不会有回复。"
                    "建议至少插入 $company / $first_name，或把文案改成多套轮换。")
    elif pv and not (pv & PERSONAL_VARS):
        warn.append("有变量但都不是公司名/人名/国家这类个性化字段，内容仍然高度雷同。")
    elif not pv & {"company", "first_name"}:
        warn.append("没用 $company 或 $first_name，收件人看不出这封是写给他的。")

    # 名单
    out("")
    out("=" * 64)
    out("名单")
    out("=" * 64)

    done = sent_emails(load_log())
    queue, invalid, dup_email, skipped_var, skipped_company = build_queue(cfg, leads, done)

    out("总行数      %d" % len(leads))
    out("可发        %d" % len(queue))
    out("邮箱格式错  %d" % len(invalid))
    out("邮箱重复    %d" % len(dup_email))
    out("同公司重复  %d" % len(skipped_company))
    out("缺字段跳过  %d" % len(skipped_var))

    if invalid:
        out("")
        out("格式有问题的行：")
        for lead, reason in invalid[:20]:
            out("  第 %-4s %-34s %s" % (lead.get("_line", "?"), lead.get("email") or "(空)", reason))
        if len(invalid) > 20:
            out("  ... 还有 %d 条" % (len(invalid) - 20))

    if skipped_company:
        out("")
        out("同公司多条记录（只发第一条）：")
        for lead in skipped_company[:15]:
            out("  第 %-4s %-30s %s" % (lead.get("_line", "?"), lead.get("company", "")[:28],
                                        lead.get("email", "")))
        if len(skipped_company) > 15:
            out("  ... 还有 %d 条" % (len(skipped_company) - 15))

    if skipped_var:
        out("")
        out("缺字段（模板用到了但这行没填，发出去会是空句）：")
        for lead, miss in skipped_var[:15]:
            out("  第 %-4s %-30s 缺 %s" % (lead.get("_line", "?"),
                                            lead.get("company", "")[:28], ", ".join(miss)))
        if len(skipped_var) > 15:
            out("  ... 还有 %d 条" % (len(skipped_var) - 15))

    # 进度
    daily = int(cfg.get("daily_limit", 25))
    today = sent_today(load_log())
    out("")
    out("=" * 64)
    out("进度")
    out("=" * 64)
    out("今日已发    %d / %d" % (today, daily))
    out("累计已发    %d" % len(done))
    out("剩余待发    %d" % len(queue))
    if queue:
        days = (len(queue) + daily - 1) // daily
        out("按当前上限约需 %d 天" % days)
    if queue:
        est = (len(queue) * (int(cfg.get("min_delay_seconds", 60)) +
                             int(cfg.get("max_delay_seconds", 180))) / 2) / 60
        out("单次跑完预计耗时 约 %.0f 分钟" % est)

    if warn:
        out("")
        out("=" * 64)
        out("建议（不影响发送，但影响效果）")
        out("=" * 64)
        for w in warn:
            out("  · " + w)

    if problems:
        out("")
        out("=" * 64)
        out("必须先修")
        out("=" * 64)
        for p in problems:
            out("  · " + p)
        return 1

    out("")
    out("检查通过。下一步：python send_cold_email.py --dry-run")
    return 0


def cmd_send(cfg, leads, dry_run):
    if not EMAIL_RE.match(cfg.get("sender_email", "")):
        die("sender_email 格式不对")
    if not (cfg.get("body_template") or "").strip():
        die("body_template 是空的，先填文案")
    unk = unknown_vars(cfg)
    if unk:
        die("模板里有拼错或不认识的变量：%s —— 会原样发给客户，先改正"
            % ", ".join("$" + x for x in unk))
    if not cfg.get("app_password"):
        die("app_password 为空。填配置文件，或设环境变量 GMAIL_APP_PASSWORD")

    log_rows = load_log()
    done = sent_emails(log_rows)
    daily = int(cfg.get("daily_limit", 25))
    today = sent_today(log_rows)
    quota = daily - today

    if quota <= 0:
        out("今日配额已用完（%d/%d），明天再跑。" % (today, daily))
        return 0

    queue, invalid, dup_email, skipped_var, skipped_company = build_queue(cfg, leads, done)

    if skipped_var:
        out("跳过 %d 条缺字段的行（模板用到了但没填，会发出空句）" % len(skipped_var))
    if skipped_company:
        out("跳过 %d 条同公司重复记录" % len(skipped_company))
    if not queue:
        out("没有可发的名单了。")
        return 0

    batch = queue[:min(quota, 9999)]
    if dry_run:
        batch = batch[:3]

    out("=" * 64)
    out(("预览模式（不发信）" if dry_run else "待发送") + " — 本次 %d 封 / 今日剩余配额 %d" % (len(batch), quota))
    out("=" * 64)

    if dry_run:
        for lead in batch:
            subj, body = render(cfg, lead)
            out("")
            out("-" * 64)
            out("To      %s" % lead["email"])
            out("Subject %s" % subj)
            out("-" * 64)
            out(body)
        out("")
        out("=" * 64)
        out("同一份文案连跑两次，变体部分的结果会不一样，这是正常的。")
        return 0

    try:
        ans = input("确认发送请输入 yes，其他任意内容取消：").strip().lower()
    except (EOFError, KeyboardInterrupt):
        ans = ""
    if ans != "yes":
        out("已取消，没有发出任何邮件。")
        return 0

    context = ssl.create_default_context()
    px = proxy_of(cfg)
    if px:
        out("经代理 %s:%d 连接 %s" % (px[0], px[1], cfg.get("smtp_host", "smtp.gmail.com")))
    try:
        server = make_smtp(cfg)
        server.login(cfg["sender_email"], cfg["app_password"])
    except smtplib.SMTPAuthenticationError:
        die("登录失败。检查：1) 两步验证开了没 2) 用的是 16 位应用专用密码，不是账号密码")
    except (socket.timeout, TimeoutError):
        die("连接超时。" + ("代理没通，检查代理软件是否在运行、端口是否对" if px
                          else "国内直连 Gmail 不通，必须先配 SOCKS5 代理（Clash 一般填 127.0.0.1:7890）"))
    except OSError as e:
        die("连不上邮件服务器：%s" % e)
    except Exception as e:
        die("连不上 SMTP：%s" % e)

    out("已登录 %s" % cfg["sender_email"])
    out("")

    ok = fail = 0
    lo = int(cfg.get("min_delay_seconds", 60))
    hi = int(cfg.get("max_delay_seconds", 180))

    try:
        for idx, lead in enumerate(batch, start=1):
            addr = lead["email"]
            subj, body = render(cfg, lead)
            msg = EmailMessage()
            msg["From"] = formataddr((cfg.get("sender_name", ""), cfg["sender_email"]))
            msg["To"] = addr
            msg["Subject"] = subj
            msg["Message-ID"] = make_msgid(domain=cfg["sender_email"].split("@")[-1])
            msg.set_content(body)

            try:
                server.send_message(msg)
                append_log(addr, lead.get("company", ""), "sent")
                ok += 1
                out("[%2d/%2d] 已发  %s" % (idx, len(batch), addr))
            except smtplib.SMTPRecipientsRefused as e:
                append_log(addr, lead.get("company", ""), "bounced", e)
                fail += 1
                out("[%2d/%2d] 拒收  %s  %s" % (idx, len(batch), addr, str(e)[:90]))
            except smtplib.SMTPSenderRefused as e:
                append_log(addr, lead.get("company", ""), "blocked", e)
                fail += 1
                out("[%2d/%2d] 被拦  %s  %s" % (idx, len(batch), addr, str(e)[:90]))
                out("")
                out("发件人被拒 = 账号已被限流。立即停止，明天再跑并把每日上限降到 15。")
                break
            except Exception as e:
                append_log(addr, lead.get("company", ""), "error", e)
                fail += 1
                out("[%2d/%2d] 出错  %s  %s" % (idx, len(batch), addr, str(e)[:90]))

            if idx < len(batch):
                wait = random.randint(lo, hi)
                out("        等待 %d 秒" % wait)
                time.sleep(wait)
    except KeyboardInterrupt:
        out("")
        out("手动中断。已发的都记在 sent_log.csv，下次会跳过。")
    finally:
        try:
            server.quit()
        except Exception:
            pass

    total_today = sent_today(load_log())
    out("")
    out("=" * 64)
    out("本次：成功 %d，失败 %d" % (ok, fail))
    out("今日累计：%d / %d" % (total_today, daily))
    if fail:
        rate = fail * 100.0 / max(ok + fail, 1)
        out("失败率 %.0f%%" % rate)
        if rate > 5:
            out("超过 5%，先停下来查名单质量（见 sent_log.csv 的 error 列）。")
    return 0


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    ap = argparse.ArgumentParser(description="Gmail 冷邮件批量发送")
    ap.add_argument("--check", action="store_true", help="只检查，不发信")
    ap.add_argument("--dry-run", action="store_true", help="预览，不发信")
    args = ap.parse_args()

    cfg = load_config()
    leads = load_leads()

    if args.check:
        return cmd_check(cfg, leads)
    if args.dry_run:
        return cmd_send(cfg, leads, dry_run=True)
    return cmd_send(cfg, leads, dry_run=False)


if __name__ == "__main__":
    sys.exit(main())
