#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
发送引擎：模板轮换 + 拟人节奏 + 真实进度

进度口径（前端只能读这个，不能自己算）：
    done = ok + failed + bounced    每处理完一封才 +1
    total = 本批计划发送数
    中止时 done 停在实际值，不补满
"""

import math
import random
import smtplib
import threading
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from string import Template

import send_cold_email as core
import send_snapshots
import ai_writer
import store
import gmail_api
import mail_accounts

STATE_LOCK = threading.RLock()
START_LOCK = threading.RLock()
STOP_EVENT = threading.Event()
SEND_ALLOWED = True


def set_send_allowed(allowed):
    global SEND_ALLOWED
    SEND_ALLOWED = bool(allowed)
    return SEND_ALLOWED

# 海关数据里的国家/产品是中文，英文文案要用英文版
COUNTRY_EN = {
    "巴拉圭": "Paraguay", "厄瓜多尔": "Ecuador", "哥伦比亚": "Colombia", "巴西": "Brazil",
    "中国": "China", "印度": "India", "印度尼西亚": "Indonesia", "哈萨克斯坦": "Kazakhstan",
    "乌克兰": "Ukraine", "美国": "United States", "德国": "Germany", "俄罗斯": "Russia",
    "以色列": "Israel", "刚果民主共和国": "DR Congo", "墨西哥": "Mexico", "加拿大": "Canada",
    "越南": "Vietnam", "秘鲁": "Peru", "瑞士": "Switzerland", "开曼群岛": "Cayman Islands",
    "澳大利亚": "Australia", "波兰": "Poland", "尼日利亚": "Nigeria", "意大利": "Italy",
    "阿联酋": "UAE", "新西兰": "New Zealand", "保加利亚": "Bulgaria", "爱沙尼亚": "Estonia",
    "中国香港": "Hong Kong, China", "英国": "United Kingdom", "法国": "France",
    "西班牙": "Spain", "荷兰": "Netherlands", "比利时": "Belgium", "日本": "Japan",
    "韩国": "South Korea", "泰国": "Thailand", "马来西亚": "Malaysia", "新加坡": "Singapore",
    "菲律宾": "Philippines", "巴基斯坦": "Pakistan", "土耳其": "Turkey", "沙特阿拉伯": "Saudi Arabia",
    "埃及": "Egypt", "南非": "South Africa", "阿根廷": "Argentina", "智利": "Chile",
    "危地马拉": "Guatemala", "洪都拉斯": "Honduras", "哥斯达黎加": "Costa Rica",
    "多米尼加": "Dominican Republic", "玻利维亚": "Bolivia", "乌拉圭": "Uruguay",
}

UNSUBSCRIBE_DEFAULT = "If you prefer not to receive further emails, reply with \"unsubscribe\" and I will remove you from future outreach."

PRODUCT_EN = {
    "自行车": "bicycles", "手推车": "strollers", "毛绒玩具": "plush toys",
    "骑乘吉普车": "ride-on jeeps", "发胶": "hair gel", "毛巾": "towels",
    "玩具": "toys", "童车": "kids bikes", "电动车": "e-bikes", "配件": "parts",
}


def _en(mapping, value):
    v = (value or "").strip()
    return mapping.get(v, v)

STATE = {
    "running": False,
    "phase": "idle",          # idle / login / sending / resting / waiting / done / stopped / error
    "batch_id": "",
    "account_id": "",
    "account_label": "",
    "account_provider": "",
    "sender_email": "",
    "total": 0,
    "done": 0,
    "ok": 0,
    "failed": 0,
    "bounced": 0,
    "current_email": "",
    "current_company": "",
    "current_template": "",
    "next_in": 0,
    "next_at": 0,          # 等待结束的绝对时间戳，前端用它算倒计时才不会抖
    "started_at": "",
    "finished_at": "",
    "error": "",
    "lines": [],
}


def snapshot(since=0):
    with STATE_LOCK:
        s = dict(STATE)
        s["lines"] = STATE["lines"][since:]
        s["next_cursor"] = len(STATE["lines"])
    s["percent"] = round(s["done"] * 100.0 / s["total"], 1) if s["total"] else 0.0
    return s


def _set(**kw):
    with STATE_LOCK:
        STATE.update(kw)


def _line(text):
    with STATE_LOCK:
        STATE["lines"].append({
            "t": datetime.now().strftime("%H:%M:%S"),
            "text": text,
        })
        if len(STATE["lines"]) > 800:
            del STATE["lines"][:200]


# ---------------- 拟人节奏 ----------------

def human_delay(cfg, rng):
    """
    对数正态分布，而不是均匀分布。
    真人的操作间隔不是平均的：多数较快，少数明显偏慢，长尾自然出现。
    """
    lo = max(10, int(cfg.get("min_delay_seconds", 90)))
    hi = max(lo + 5, int(cfg.get("max_delay_seconds", 300)))
    median = (lo + hi) / 2.0
    sigma = float(cfg.get("delay_sigma", 0.45))
    d = rng.lognormvariate(math.log(median), sigma)
    return int(max(lo * 0.75, min(hi * 1.5, d)))


def rest_time(cfg, rng):
    lo = max(30, int(cfg.get("rest_min_seconds", 480)))
    hi = max(lo + 30, int(cfg.get("rest_max_seconds", 1200)))
    return rng.randint(lo, hi)


def in_window(cfg):
    w = cfg.get("send_window") or {}
    if not w.get("enabled"):
        return True
    now = datetime.now()
    if w.get("weekdays_only") and now.weekday() >= 5:
        return False
    try:
        sh, sm = [int(x) for x in str(w.get("start", "09:00")).split(":")]
        eh, em = [int(x) for x in str(w.get("end", "18:00")).split(":")]
    except Exception:
        return True
    cur = now.hour * 60 + now.minute
    return sh * 60 + sm <= cur <= eh * 60 + em


def seconds_to_window(cfg):
    """距离下一个发送窗口还有多久（秒）"""
    w = cfg.get("send_window") or {}
    try:
        sh, sm = [int(x) for x in str(w.get("start", "09:00")).split(":")]
    except Exception:
        return 60
    now = datetime.now()
    target = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    if w.get("weekdays_only"):
        while target.weekday() >= 5:
            target += timedelta(days=1)
    return max(60, int((target - now).total_seconds()))


def _countdown(seconds, phase="resting"):
    """
    可中断的倒计时，每秒刷新 next_in，前端才能显示真实等待。
    同时记录 next_at（绝对时间戳）——前端拿它算倒计时，
    不受轮询时机影响，不会因为读到旧值而跳回。
    """
    remain = int(seconds)
    end_at = time.time() + remain
    _set(phase=phase, next_at=end_at)
    while remain > 0 and not STOP_EVENT.is_set():
        _set(next_in=remain)
        step = 1 if remain < 60 else 2
        STOP_EVENT.wait(step)
        remain -= step
    _set(next_in=0, next_at=0)


# ---------------- 渲染 ----------------

def build_vars(cfg, lead):
    contact = (lead.get("contact_name") or "").strip()
    # 海关数据常常没有联系人，这时用设置里的兜底称呼，避免出现 "Dear there,"
    fallback = (cfg.get("salutation_fallback") or "").strip() or "there"
    first = contact.split()[0] if contact else fallback
    advs = [x.strip() for x in (lead.get("diff_1", ""), lead.get("diff_2", "")) if x and x.strip()]
    return {
        "company": lead.get("company", ""),
        "email": lead.get("email", ""),
        "first_name": first,
        "contact_name": contact,
        "country": lead.get("country", ""),
        "country_en": _en(COUNTRY_EN, lead.get("country", "")),
        "product": lead.get("product", ""),
        "product_en": _en(PRODUCT_EN, lead.get("product", "")),
        "your_city": (lead.get("your_city") or "").strip() or cfg.get("your_city", ""),
        "last_order": lead.get("last_order", ""),
        "order_count": lead.get("order_count", ""),
        "order_amount": lead.get("order_amount", ""),
        "suppliers": lead.get("suppliers", ""),
        "diff_1": lead.get("diff_1", ""),
        "diff_2": lead.get("diff_2", ""),
        "advantages_block": ("\n" + "\n".join("- " + a for a in advs)) if advs else "",
        "signature": cfg.get("signature", ""),
        "unsubscribe_line": (cfg.get("unsubscribe_line") or "").strip() or UNSUBSCRIBE_DEFAULT,
        "company_name": cfg.get("company_name", ""),
        "sender_name": cfg.get("sender_name", ""),
    }


def render_with(tpl, lead, cfg):
    """
    渲染顺序很关键：
    1. 先处理 {Hi|Hello} 随机变体（带竖线的才处理）
    2. 再替换 {first_name} 这种花括号变量
    3. 最后兼容旧的 $first_name 写法
    """
    v = build_vars(cfg, lead)
    subj = core.parse_spintax(tpl.get("subject", "") or "")
    body = core.parse_spintax(tpl.get("body", "") or "")

    def fill(m):
        key = m.group(1)
        return str(v.get(key, m.group(0)))

    subj = core.BRACE_VAR_RE.sub(fill, subj)
    body = core.BRACE_VAR_RE.sub(fill, body)

    subj = Template(subj).safe_substitute(**v).strip()
    body = Template(body).safe_substitute(**v).strip()
    unsubscribe = v["unsubscribe_line"]
    if unsubscribe and "unsubscribe" not in body.lower() and "退订" not in body:
        body = body + "\n\n" + unsubscribe
    return subj, body


def _account_info(cfg):
    return {
        "id": str(cfg.get("account_id") or ""),
        "label": str(cfg.get("account_label") or ""),
        "provider": str(cfg.get("account_provider") or ""),
        "sender_email": str(cfg.get("sender_email") or ""),
    }


def _gmail_access_token(cfg, proxy):
    token, extra = gmail_api.ensure_access_token(cfg, proxy)
    if extra:
        ga = cfg.setdefault("gmail_api", {})
        ga.update(extra)
        account_id = str(cfg.get("account_id") or "")
        if account_id:
            mail_accounts.update_gmail_state(account_id, updates=extra)
        else:
            store.patch_config({"gmail_api": ga})
    return token


def _send_gmail(cfg, raw_message, proxy):
    """每封发送前检查 token；401 时强制刷新并重试一次。"""
    token = _gmail_access_token(cfg, proxy)
    good, info = gmail_api.send_raw(token, raw_message, proxy)
    if good or "HTTP 401" not in str(info):
        return good, info
    cfg.setdefault("gmail_api", {})["expires_at"] = 0
    token = _gmail_access_token(cfg, proxy)
    return gmail_api.send_raw(token, raw_message, proxy)


# ---------------- 发送线程 ----------------

def _run(cfg, leads, batch_id, base_count=0):
    """
    base_count: 本批开始前，今天已经发出去的数量。
    用它算全局序号，这样中止后再继续时，模板轮换和长休息的节奏都是接着来的，
    不会每次都从第一套模板、第一个休息周期重新开始。
    """
    rng = random.Random()
    ok = failed = bounced = 0
    server = None
    account = _account_info(cfg)
    account_meta = {
        "account_id": account["id"],
        "account_label": account["label"],
        "sender_email": account["sender_email"],
    }
    use_api = (cfg.get("send_channel") == "gmail_api")
    templates = store.enabled_templates()
    rest_every = int(cfg.get("rest_every", 8) or 0)
    aborted = False

    try:
        _set(phase="login")
        px = core.proxy_of(cfg)

        if use_api:
            _line("正在获取 Gmail API 授权令牌…")
            _gmail_access_token(cfg, px)
            _line("授权有效（Gmail API 通道），共 %d 封待发，已载入 %d 套模板"
                  % (len(leads), len(templates)))
        else:
            _line("正在登录 %s %s" % (cfg.get("sender_email", ""),
                                     ("（经代理 %s:%d）" % px) if px else "（直连）"))
            server = core.make_smtp(cfg)
            server.login(cfg["sender_email"], cfg["app_password"])
            _line("登录成功，共 %d 封待发，已载入 %d 套模板" % (len(leads), len(templates)))
        if account["label"]:
            _line("本批发件账户：%s · %s" % (account["label"], account["sender_email"]))

        history_bodies = send_snapshots.all_ai_bodies()  # 全历史 AI 正文，供相似度比对
        _line("相似度去重基准：%d 封历史 AI 邮件" % len(history_bodies))
        for idx, lead in enumerate(leads, start=1):
            if STOP_EVENT.is_set():
                break

            # 不在发送窗口内就等
            if not in_window(cfg):
                wait = seconds_to_window(cfg)
                _line("不在发送时段内，等待 %d 分钟后继续" % (wait // 60))
                _countdown(wait, phase="waiting")
                if STOP_EVENT.is_set():
                    break

            tpl = store.pick_template(base_count + idx - 1)
            if tpl is None:
                raise RuntimeError("没有可用的邮件模板")

            _set(phase="sending", current_email=lead.get("email", ""),
                 current_company=lead.get("company", ""), current_template=tpl.get("name", ""),
                 next_at=0, next_in=0)

            subject, body = render_with(tpl, lead, cfg)
            # 全 AI 化发送：每封必须 AI 生成并发出；fatal 时停止批次等待人工修复。
            ai_used = False
            ai_error = ""
            if cfg.get("ai_enabled"):
                ai_result = ai_writer.compose(cfg, lead, tpl, brief=cfg.get("ai_brief"),
                                              history_bodies=history_bodies)
                if ai_result.get("fatal"):
                    raise RuntimeError(
                        "AI 生成无法继续，本批已停止等待人工修复：%s" % ai_result.get("error"))
                subject = ai_result["subject"]
                body = ai_result["body"]
                unsub = str(cfg.get("unsubscribe_line") or "").strip()
                if unsub and "unsubscribe" not in body.lower() and "退订" not in body:
                    body = body + "\n\n" + unsub
                ai_used = True
                history_bodies.append(ai_result["body"])
                sim = ai_result.get("similarity")
                if ai_result.get("best_effort"):
                    _line("[修正后发送] 相似度 %.0f%% · %s" % (
                        (sim or 0) * 100, ai_result.get("note", "")))
            msg = EmailMessage()
            msg["From"] = formataddr((cfg.get("sender_name", ""), cfg["sender_email"]))
            msg["To"] = lead["email"]
            msg["Subject"] = subject
            msg["Message-ID"] = make_msgid(domain=cfg["sender_email"].split("@")[-1])
            msg.set_content(body)

            def write_snapshot(final_status, final_error="", provider_id=""):
                """每封实际尝试的邮件留一份不可变副本，用于事后回看正文。"""
                try:
                    send_snapshots.append({
                        "batch_id": batch_id,
                        "lead_id": lead["id"],
                        "email": lead.get("email", ""),
                        "company": lead.get("company", ""),
                        "subject": subject,
                        "body": body,
                        "sender_name": cfg.get("sender_name", ""),
                        "sender_email": cfg.get("sender_email", ""),
                        "account_id": account.get("id", ""),
                        "account_label": account.get("label", ""),
                        "template_id": tpl.get("id", ""),
                        "template_name": tpl.get("name", ""),
                        "structure_name": str(cfg.get("ai_structure_name") or ""),
                        "status": final_status,
                        "error": str(final_error or "")[:300],
                        "message_id": str(msg.get("Message-ID") or ""),
                        "provider_id": str(provider_id or ""),
                        "ai_used": bool(ai_used),
                        "ai_model": str(cfg.get("ai_model") or "") if ai_used else "",
                        "ai_error": str(ai_error or ""),
                        "sent_at": store._now(),
                    })
                except Exception:
                    pass

            status, err = "sent", ""
            provider_id = ""
            # 先落“发送中”状态：若进程在发送后崩溃，该线索不会被自动重发。
            store.set_status(lead["id"], "sending", batch_id=batch_id,
                             error="", template_id=tpl["id"], **account_meta)
            try:
                if use_api:
                    good, info = _send_gmail(cfg, msg.as_bytes(), px)
                    if not good:
                        raise RuntimeError(info)
                    provider_id = info
                else:
                    server.send_message(msg)
                ok += 1
                _line("[%d/%d] 成功  %s" % (idx, len(leads), lead["email"]))
            except smtplib.SMTPRecipientsRefused as e:
                status, err = "bounced", str(e)[:200]
                bounced += 1
                _line("[%d/%d] 退信  %s" % (idx, len(leads), lead["email"]))
            except smtplib.SMTPSenderRefused as e:
                status, err = "failed", "发件人被拒：" + str(e)[:150]
                failed += 1
                _line("[%d/%d] 失败  %s — 发件人被拒，账号可能被限流" % (idx, len(leads), lead["email"]))
                store.set_status(lead["id"], status, batch_id=batch_id, sent_at=store._now(),
                                 error=err, template_id=tpl["id"], **account_meta)
                core.append_log(lead["email"], lead.get("company", ""), "blocked", err, account=account)
                write_snapshot(status, err)
                _set(done=ok + failed + bounced, ok=ok, failed=failed, bounced=bounced)
                _set(error="账号被限流，已中止")
                aborted = True
                break
            except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, OSError) as e:
                status, err = "failed", "连接中断：" + str(e)[:150]
                failed += 1
                _line("[%d/%d] 失败  %s — 连接中断，后续暂停" % (idx, len(leads), lead["email"]))
                store.set_status(lead["id"], status, batch_id=batch_id, sent_at=store._now(),
                                 error=err, template_id=tpl["id"], **account_meta)
                core.append_log(lead["email"], lead.get("company", ""), "error", err, account=account)
                write_snapshot(status, err)
                _set(done=ok + failed + bounced, ok=ok, failed=failed, bounced=bounced)
                _set(error="连接中断，已中止")
                aborted = True
                break
            except Exception as e:
                status, err = "failed", str(e)[:200]
                failed += 1
                _line("[%d/%d] 失败  %s — %s" % (idx, len(leads), lead["email"], str(e)[:60]))

            store.set_status(lead["id"], status, batch_id=batch_id, sent_at=store._now(),
                             error=err, template_id=tpl["id"], **account_meta)
            core.append_log(lead["email"], lead.get("company", ""), "bounced" if status == "bounced" else "sent"
                            if status == "sent" else "error", err, account=account)
            write_snapshot(status, err, provider_id)

            # 只有在结果确定后才推进进度
            with STATE_LOCK:
                STATE["done"] = ok + failed + bounced
                STATE["ok"] = ok
                STATE["failed"] = failed
                STATE["bounced"] = bounced
            store.update_batch(batch_id, ok=ok, failed=failed, bounced=bounced)

            if idx >= len(leads):
                break

            # 长休息：每 N 封之后，模拟"处理别的事"。用全局序号，续发时节奏不重置
            if rest_every and (base_count + idx) % rest_every == 0 \
                    and rng.random() < float(cfg.get("rest_probability", 0.85)):
                r = rest_time(cfg, rng)
                _line("休息 %d 分 %d 秒（每 %d 封一次，模拟真人节奏）" % (r // 60, r % 60, rest_every))
                _countdown(r, phase="resting")
            else:
                d = human_delay(cfg, rng)
                _line("间隔 %d 秒" % d)
                _countdown(d, phase="resting")

            if STOP_EVENT.is_set():
                break

        stopped = STOP_EVENT.is_set()
        final_phase = "stopped" if stopped else ("error" if aborted else "done")
        final_status = "stopped" if stopped else ("error" if aborted else "finished")
        _set(phase=final_phase,
             finished_at=store._now(), current_email="", current_company="", next_in=0)
        store.update_batch(batch_id, status=final_status,
                           finished_at=store._now(), ok=ok, failed=failed, bounced=bounced)
        _line("本轮结束：成功 %d，失败 %d，退信 %d" % (ok, failed, bounced))

    except smtplib.SMTPAuthenticationError:
        _line("登录失败：检查两步验证是否开启、应用专用密码是否正确")
        _set(phase="error", error="登录失败，检查应用专用密码")
        store.update_batch(batch_id, status="error", finished_at=store._now(),
                           ok=ok, failed=failed, bounced=bounced)
    except (TimeoutError, OSError) as e:
        if core.proxy_of(cfg):
            msg = "连接超时：检查代理是否在运行"
        else:
            msg = "连接超时：网络到 %s 不通" % (cfg.get("smtp_host") or "邮件服务器")
        _line("%s（%s）" % (msg, str(e)[:80]))
        _set(phase="error", error=msg)
        store.update_batch(batch_id, status="error", finished_at=store._now(),
                           ok=ok, failed=failed, bounced=bounced)
    except Exception as e:
        _line("异常：%s" % str(e)[:150])
        _set(phase="error", error=str(e)[:150])
        store.update_batch(batch_id, status="error", finished_at=store._now(),
                           ok=ok, failed=failed, bounced=bounced)
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass
        with STATE_LOCK:
            STATE["running"] = False
            if STATE["phase"] in ("login", "sending", "resting", "waiting"):
                STATE["phase"] = "stopped"
            STATE["next_in"] = 0


def _start_locked(cfg, limit=None):
    if not SEND_ALLOWED:
        raise RuntimeError("当前是预览版，真实发送已禁用；请回到 v1 稳定版发信")
    if STATE["running"]:
        raise RuntimeError("正在发送中")

    account = _account_info(cfg)
    account_meta = {
        "account_id": account["id"],
        "account_label": account["label"],
        "sender_email": account["sender_email"],
    }
    templates = store.enabled_templates()
    if not templates:
        raise RuntimeError("还没有可用的邮件模板")
    if cfg.get("send_channel") == "gmail_api":
        ga = cfg.get("gmail_api") or {}
        if not ga.get("refresh_token"):
            raise RuntimeError("Gmail API 还没授权，先到「设置 → 邮箱账户」连接 Gmail")
    elif not cfg.get("app_password"):
        raise RuntimeError("当前邮箱还没有填写 SMTP 密码或客户端授权码")
    if not core.EMAIL_RE.match(cfg.get("sender_email", "") or ""):
        raise RuntimeError("发件邮箱格式不对")

    items = store.leads_with_meta()
    queued = [x for x in items if x.get("status") == "queued"]
    if not queued:
        raise RuntimeError("任务队列是空的，先到「线索导入」把线索导入任务")

    log_rows = core.load_log()
    # 历史去重是全账户共享的：切换邮箱不会让同一客户被重复开发。
    suppressed_emails = {str(r.get("email", "")).strip().lower() for r in log_rows
                         if r.get("status") in ("sent", "bounced")}
    suppressed_companies = {store._norm_name(r.get("company")) for r in log_rows
                            if r.get("status") in ("sent", "bounced") and store._norm_name(r.get("company"))}
    eligible = []
    seen_emails = set()
    invalid_count = 0
    for lead in queued:
        addr = (lead.get("email") or "").strip().lower()
        company_key = store._norm_name(lead.get("company"))
        if not core.EMAIL_RE.match(addr):
            invalid_count += 1
            store.set_status(lead["id"], "failed", error="邮箱格式无效", sent_at="", **account_meta)
            continue
        if addr in suppressed_emails or company_key and company_key in suppressed_companies:
            continue
        if addr in seen_emails:
            continue
        seen_emails.add(addr)
        eligible.append(lead)
    queued = eligible
    if not queued:
        raise RuntimeError("没有可发送的线索（已拦截历史已发/退信公司和无效邮箱 %d 条）" % invalid_count)

    if cfg.get("dedupe_by_company", True):
        seen, deduped = set(), []
        for x in queued:
            key = store._norm_name(x.get("company"))
            if key and key in seen:
                continue
            seen.add(key)
            deduped.append(x)
    else:
        deduped = queued

    per_run = int(cfg.get("daily_limit", 25) or 25)
    today_count = core.sent_today(log_rows)
    quota = per_run - today_count
    if quota <= 0:
        raise RuntimeError("今日配额已用完（%d / %d），明天再发" % (today_count, per_run))

    batch_leads = deduped[:min(quota, limit or quota)]
    if not batch_leads:
        raise RuntimeError("没有可发送的线索")

    batch_id = store.new_batch(
        len(batch_leads),
        account_id=account["id"],
        account_label=account["label"],
        account_provider=account["provider"],
        sender_email=account["sender_email"],
    )
    STOP_EVENT.clear()

    with STATE_LOCK:
        STATE.update({
            "running": True, "phase": "login", "batch_id": batch_id,
            "account_id": account["id"], "account_label": account["label"],
            "account_provider": account["provider"], "sender_email": account["sender_email"],
            "total": len(batch_leads), "done": 0, "ok": 0, "failed": 0, "bounced": 0,
            "current_email": "", "current_company": "", "current_template": "",
            "next_in": 0, "started_at": store._now(), "finished_at": "",
            "error": "", "lines": [],
        })

    t = threading.Thread(target=_run, args=(cfg, batch_leads, batch_id, today_count), daemon=True)
    t.start()
    return True, batch_id, len(batch_leads)


def start(cfg, limit=None):
    """启动一批。账户切换和启动共用一把锁，避免发送中换号。"""
    with START_LOCK:
        return _start_locked(cfg, limit)


def activate_account(account_id, project_id=None):
    """只允许在空闲时切换发件账户。"""
    with START_LOCK:
        if STATE["running"]:
            raise RuntimeError("正在发送中，停止或等待本批完成后才能切换邮箱")
        account = mail_accounts.activate_account(account_id, project_id)
        return mail_accounts.public_account(account)


def stop():
    STOP_EVENT.set()
    _line("收到中止指令，当前这封处理完就停")
    return True
