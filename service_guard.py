#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local service guard for the workbench and T-cloud collector."""

import argparse
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
SERVICE_DIR = ROOT / "_leadgen" / "tcloud-collect"
LOG_DIR = ROOT / "logs"
PID_DIR = LOG_DIR / "pids"
GUARD_LOG = LOG_DIR / "guard.log"
APP_LOG = LOG_DIR / "workbench.log"
TCLOUD_LOG = LOG_DIR / "tcloud.log"

APP_PORT = 8766
TCLOUD_PORT = 8787


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(message):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if GUARD_LOG.exists() and GUARD_LOG.stat().st_size > 2 * 1024 * 1024:
        backup = GUARD_LOG.with_suffix(".log.1")
        backup.unlink(missing_ok=True)
        GUARD_LOG.replace(backup)
    with GUARD_LOG.open("a", encoding="utf-8") as handle:
        handle.write("[%s] %s\n" % (now(), message))


def port_open(port):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(1.2)
    try:
        return sock.connect_ex(("127.0.0.1", port)) == 0
    finally:
        sock.close()


def healthy(port):
    """Return ok/conflict/down. HTTP is sent directly, never through a proxy."""
    if not port_open(port):
        return "down"
    path = "/api/overview" if port == APP_PORT else "/api/health"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        response = conn.getresponse()
        payload = json.loads(response.read().decode("utf-8"))
        if response.status != 200:
            return "conflict"
        if port == APP_PORT:
            return "ok" if isinstance(payload.get("counts"), dict) else "conflict"
        return "ok" if payload.get("ok") is True else "conflict"
    except Exception:
        return "conflict"
    finally:
        conn.close()


def find_node():
    candidates = []
    explicit = os.environ.get("TCLOUD_NODE", "").strip()
    if explicit:
        candidates.append(Path(explicit))
    candidates.extend([
        ROOT / "runtime" / "node" / "node.exe",
        Path.home() / ".workbuddy" / "binaries" / "node" / "versions" / "22.22.2-6" / "node.exe",
    ])
    for item in candidates:
        if item.exists():
            return str(item)
    found = shutil.which("node")
    return found or ""


def _spawn(command, cwd, log_path, pid_path):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    PID_DIR.mkdir(parents=True, exist_ok=True)
    with log_path.open("ab") as stream:
        stream.write(("\n===== start %s =====\n" % now()).encode("utf-8"))
        stream.flush()
        kwargs = {
            "cwd": str(cwd),
            "stdin": subprocess.DEVNULL,
            "stdout": stream,
            "stderr": subprocess.STDOUT,
        }
        if os.name == "nt":
            kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        proc = subprocess.Popen(command, **kwargs)
    pid_path.write_text(str(proc.pid), encoding="ascii")
    return proc.pid


def start_app():
    command = [
        sys.executable,
        str(APP_DIR / "app.py"),
        "--no-browser",
        "--port",
        str(APP_PORT),
    ]
    return _spawn(command, APP_DIR, APP_LOG, PID_DIR / "workbench.pid")


def start_tcloud():
    node = find_node()
    if not node:
        raise RuntimeError("Node.js not found")
    server = SERVICE_DIR / "src" / "server.mjs"
    if not server.exists():
        raise RuntimeError("T-cloud server.mjs not found")
    return _spawn([node, str(server)], SERVICE_DIR, TCLOUD_LOG, PID_DIR / "tcloud.pid")


def ensure_once():
    result = {"ok": True, "checked_at": now(), "services": {}}
    for name, port, starter in (
        ("tcloud", TCLOUD_PORT, start_tcloud),
        ("workbench", APP_PORT, start_app),
    ):
        state = healthy(port)
        item = {"port": port, "before": state, "action": "none"}
        if state == "conflict":
            item["action"] = "port_conflict"
            result["ok"] = False
            log("%s port %d is occupied by an unknown service; not touching it" % (name, port))
        elif state == "down":
            try:
                item["pid"] = starter()
                item["action"] = "started"
                deadline = time.time() + 20
                while time.time() < deadline and healthy(port) != "ok":
                    time.sleep(0.4)
                if healthy(port) != "ok":
                    item["action"] = "start_not_ready"
                    result["ok"] = False
                    log("%s started but health check did not pass" % name)
            except Exception as exc:
                item["action"] = "start_failed"
                item["error"] = str(exc)[:200]
                result["ok"] = False
                log("%s start failed: %s" % (name, exc))
        result["services"][name] = item
    if result["ok"]:
        log("health check passed")
    return result


def task_name():
    digest = hashlib.sha1(str(ROOT).casefold().encode("utf-8")).hexdigest()[:8]
    return "WorkBuddy-Lead-Outreach-" + digest


def _ps_quote(value):
    return "'" + str(value).replace("'", "''") + "'"


def install_autostart():
    if os.name != "nt":
        raise RuntimeError("Windows only")
    python = Path(sys.executable)
    pythonw = python.with_name("pythonw.exe")
    runner = pythonw if pythonw.exists() else python
    name = task_name()
    action = (
        "New-ScheduledTaskAction -Execute %s -Argument %s -WorkingDirectory %s"
        % (
            _ps_quote(runner),
            _ps_quote('"%s" --once' % (APP_DIR / "service_guard.py")),
            _ps_quote(ROOT),
        )
    )
    script = (
        "$OutputEncoding=[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        + "$ErrorActionPreference='Stop';"
        + "$a=" + action + ";"
        + "$t1=New-ScheduledTaskTrigger -AtLogOn;"
        + "$t2=New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) "
        + "-RepetitionInterval (New-TimeSpan -Minutes 1);"
        + "$s=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries "
        + "-DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew "
        + "-ExecutionTimeLimit (New-TimeSpan -Minutes 2);"
        + "$u=\"$env:USERDOMAIN\\$env:USERNAME\";"
        + "$p=New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Limited;"
        + "Register-ScheduledTask -TaskName " + _ps_quote(name) + " -Action $a -Trigger @($t1,$t2) "
        + "-Principal $p -Settings $s -Description 'WorkBuddy local workbench health guard' -Force | Out-Null;"
        + "Get-ScheduledTask -TaskName " + _ps_quote(name)
        + " | Select-Object TaskName,State | ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "register failed")[:500])
    log("autostart installed: " + name)
    return {"ok": True, "task": name, "detail": proc.stdout.strip()}


def remove_autostart():
    name = task_name()
    proc = subprocess.run(
        [
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "Unregister-ScheduledTask -TaskName %s -Confirm:$false -ErrorAction Stop"
            % _ps_quote(name),
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "remove failed")[:500])
    log("autostart removed: " + name)
    return {"ok": True, "task": name}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="check and start missing services once")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--install-autostart", action="store_true")
    parser.add_argument("--remove-autostart", action="store_true")
    args = parser.parse_args()

    try:
        if args.install_autostart:
            print(json.dumps(install_autostart(), ensure_ascii=False))
            return 0
        if args.remove_autostart:
            print(json.dumps(remove_autostart(), ensure_ascii=False))
            return 0
        if args.once:
            result = ensure_once()
            print(json.dumps(result, ensure_ascii=False))
            return 0 if result["ok"] else 1
        while True:
            ensure_once()
            time.sleep(max(5, args.interval))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        log("fatal: " + str(exc))
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
