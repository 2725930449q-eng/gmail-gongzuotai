#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gmail API 发送通道（走 HTTPS 443，不碰 SMTP 端口）

为什么需要它：国内直连 smtp.gmail.com 不通，代理服务商又封了 SMTP 端口，
但 443 是通的。Gmail API 用 HTTPS 发信，能绕过这两道封锁。

流程：
    1. 生成授权链接 -> 用户在浏览器点"允许"
    2. Google 回调到 http://127.0.0.1:8765/oauth/callback?code=...
    3. 用 code 换 refresh_token（长期有效）
    4. 发信时用 refresh_token 换 access_token，调 messages/send
"""

import base64
import json
import socket
import ssl
import time
from urllib.parse import urlencode, urlparse

import send_cold_email as core

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SEND_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
SCOPE = "https://www.googleapis.com/auth/gmail.send"


# ---------------- 极简 HTTPS 客户端（支持 SOCKS5 代理） ----------------

def _decode_chunked(data):
    out = b""
    while data:
        line, _, rest = data.partition(b"\r\n")
        try:
            size = int(line.strip().split(b";")[0], 16)
        except ValueError:
            break
        if size == 0:
            break
        out += rest[:size]
        data = rest[size + 2:]
    return out


def https_request(method, url, headers=None, body=None, proxy=None, timeout=30):
    """返回 (status, body_text)。代理沿用全局 SOCKS5 配置"""
    u = urlparse(url)
    host = u.hostname
    port = u.port or 443
    path = u.path or "/"
    if u.query:
        path += "?" + u.query

    sock = None
    proxy_fail = ""
    if proxy:
        try:
            sock = core.socks5_connect(host, port, proxy[0], proxy[1], timeout)
        except ConnectionRefusedError as e:
            proxy_fail = "连不上代理 %s:%d（%s）" % (proxy[0], proxy[1], str(e)[:60])
        except OSError as e:
            proxy_fail = "代理 %s:%d 连接失败（%s）" % (proxy[0], proxy[1], str(e)[:60])
        except Exception as e:
            proxy_fail = "代理连接异常（%s）" % str(e)[:60]
    if sock is None:
        # 代理不可用 → 自动回退直连：网络本身可达 Google 时无缝工作。
        try:
            sock = socket.create_connection((host, port), timeout)
        except OSError as e:
            if proxy_fail:
                raise RuntimeError(
                    "%s；直连 %s 也失败（%s）。解决：启动可访问 Google 的代理并在"
                    "工作台代理设置里填对端口，或改用可直连 Google 的网络"
                    % (proxy_fail, host, str(e)[:60]))
            raise RuntimeError(
                "连接 %s 失败（%s）—— 检查网络是否可访问 Google；"
                "需要代理时在系统设置里启用并填对端口" % (host, str(e)[:60]))

    ctx = ssl.create_default_context()
    tls = ctx.wrap_socket(sock, server_hostname=host)
    tls.settimeout(timeout)

    headers = dict(headers or {})
    headers.setdefault("Host", host)
    headers.setdefault("User-Agent", "OutreachDesk/1.0")
    headers.setdefault("Accept", "application/json")
    headers["Connection"] = "close"
    if body is not None:
        headers["Content-Length"] = str(len(body))

    head = "%s %s HTTP/1.1\r\n" % (method, path)
    head += "".join("%s: %s\r\n" % (k, v) for k, v in headers.items())
    tls.sendall(head.encode("utf-8") + b"\r\n" + (body or b""))

    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = tls.recv(4096)
        if not chunk:
            break
        buf += chunk

    head_raw, _, rest = buf.partition(b"\r\n\r\n")
    lines = head_raw.split(b"\r\n")
    if not lines or len(lines[0].split()) < 2:
        tls.close()
        raise RuntimeError("HTTPS 响应异常：%r" % head_raw[:120])
    status = int(lines[0].split()[1])

    hdrs = {}
    for line in lines[1:]:
        if b":" in line:
            k, v = line.split(b":", 1)
            hdrs[k.decode("latin-1").lower().strip()] = v.decode("latin-1").strip()

    data = rest
    if hdrs.get("transfer-encoding", "").lower() == "chunked":
        while not (data.endswith(b"0\r\n\r\n") or data.endswith(b"0\r\n")):
            chunk = tls.recv(8192)
            if not chunk:
                break
            data += chunk
        data = _decode_chunked(data)
    else:
        try:
            length = int(hdrs.get("content-length", "0") or 0)
        except ValueError:
            length = 0
        while len(data) < length:
            chunk = tls.recv(8192)
            if not chunk:
                break
            data += chunk

    tls.close()
    return status, data.decode("utf-8", "replace")


# ---------------- OAuth ----------------

def build_auth_url(client_id, redirect_uri, state=""):
    q = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPE,
        "access_type": "offline",     # 关键：不写这个拿不到 refresh_token
        "prompt": "consent",          # 强制每次都发 refresh_token
        "include_granted_scopes": "true",
    }
    if state:
        q["state"] = state
    return AUTH_URL + "?" + urlencode(q)


def exchange_code(code, client_id, client_secret, redirect_uri, proxy=None):
    body = urlencode({
        "code": code,
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }).encode()
    status, text = https_request(
        "POST", TOKEN_URL,
        {"Content-Type": "application/x-www-form-urlencoded"},
        body, proxy)
    if status != 200:
        raise RuntimeError("换取 token 失败（HTTP %d）：%s" % (status, text[:200]))
    return json.loads(text)


def refresh_token(client_id, client_secret, refresh_token, proxy=None):
    body = urlencode({
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "refresh_token",
    }).encode()
    status, text = https_request(
        "POST", TOKEN_URL,
        {"Content-Type": "application/x-www-form-urlencoded"},
        body, proxy)
    if status != 200:
        raise RuntimeError("刷新 token 失败（HTTP %d）：%s" % (status, text[:200]))
    return json.loads(text)


# ---------------- 发信 ----------------

def send_raw(access_token, raw_message, proxy=None):
    """raw_message: bytes（完整 MIME）。返回 (ok, info)"""
    b64 = base64.urlsafe_b64encode(raw_message).decode("ascii")
    payload = json.dumps({"raw": b64}).encode("utf-8")
    status, text = https_request(
        "POST", SEND_URL,
        {"Authorization": "Bearer " + access_token,
         "Content-Type": "application/json"},
        payload, proxy)

    if status == 200:
        try:
            return True, json.loads(text).get("id", "")
        except Exception:
            return True, ""
    return False, "HTTP %d: %s" % (status, text[:300])


def ensure_access_token(cfg, proxy=None):
    """拿可用的 access_token，过期就刷新。返回 (token, 新配置片段)"""
    ga = cfg.get("gmail_api") or {}
    token = ga.get("access_token") or ""
    exp = float(ga.get("expires_at") or 0)

    if token and time.time() < exp - 60:
        return token, {}

    rt = ga.get("refresh_token") or ""
    cid = ga.get("client_id") or ""
    cs = ga.get("client_secret") or ""
    if not (rt and cid and cs):
        raise RuntimeError("Gmail API 还没授权，先到设置里点「连接 Gmail」")

    d = refresh_token(cid, cs, rt, proxy)
    token = d.get("access_token") or ""
    if not token:
        raise RuntimeError("刷新 access_token 失败：%s" % str(d)[:200])
    return token, {
        "access_token": token,
        "expires_at": time.time() + int(d.get("expires_in", 3600)),
    }


def status(cfg):
    ga = cfg.get("gmail_api") or {}
    return {
        "configured": bool(ga.get("client_id") and ga.get("client_secret")),
        "authorized": bool(ga.get("refresh_token")),
        "email": ga.get("email", ""),
        "expires_at": ga.get("expires_at", 0),
    }
