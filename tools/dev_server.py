#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地开发服务器（无需 NAS / 无需 IPMI 硬件）。

做两件事，方便直接改 UI 看效果：
  1. 把 src/ui/ 当静态目录托管（index.html、api.cgi、config、dsm-wrapper.js、images/）
  2. 处理 /api.cgi：默认返回**内置模拟数据**（看着像一台超微主板）；
     加 --real 则把请求真正转给 src/ui/api.cgi 执行（本机有 ipmitool 时读真机）

用法：
    python3 tools/dev_server.py                 # mock，默认 http://127.0.0.1:8799
    python3 tools/dev_server.py --port 9000
    python3 tools/dev_server.py --real          # 执行真实 api.cgi（需要 ipmitool）
"""
import argparse
import json
import mimetypes
import os
import random
import subprocess
import sys
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI_DIR = os.path.join(ROOT, "src", "ui")
VAR_DIR = os.path.join(ROOT, "src", "var")
TOKEN_PLACEHOLDER = "__IPMIFAN_TOKEN__"

MOCK = {
    "active_mode": "full_speed",
    "fan_mode": "full_speed",
    "duties": [45, 55],
    "fans": [   # CPU 优先排序（与 daemon 一致）
        {"name": "CPU_FAN1", "rpm": 2200, "raw": "fan3"},
        {"name": "CPU_FAN2", "rpm": 1800, "raw": "fan4"},
        {"name": "SYS_FAN3", "rpm": 1320, "raw": "fan1"},
        {"name": "SYS_FAN1", "rpm": None, "raw": "fan2"},
        {"name": "SYS_FAN2", "rpm": None, "raw": "fan5"},
    ],
    "temps": [
        {"id": "pkg", "name": "Package id 0", "value": 43.0},
        {"id": "core0", "name": "Core 0", "value": 41.0},
        {"id": "systin", "name": "SYSTIN", "value": 30.0},
        {"id": "cputin", "name": "CPUTIN", "value": 24.0},
        {"id": "auxtin0", "name": "AUXTIN0", "value": 26.0},
        {"id": "auxtin2", "name": "AUXTIN2", "value": 35.0},
        {"id": "peci", "name": "PECI Agent 0", "value": 42.0},
        {"id": "pchchipcpumaxtemp", "name": "PCH_CHIP_CPU_MAX_TEMP", "value": 25.0},
        {"id": "eth1", "name": "NIC MAC Temperature", "value": 62.0},
        {"id": "disk_nvme0", "name": "nvme0 · MOCK NVMe SSD 2TB", "value": 38.0},
        {"id": "disk_nvme1", "name": "nvme1 · MOCK NVMe SSD 2TB", "value": 36.0},
        {"id": "vrmcpu", "name": "VRMCpu Temp", "value": 41.0},
        {"id": "vrmab", "name": "VRMAB Temp", "value": 44.0},
        {"id": "vrmcd", "name": "VRMCD Temp", "value": 26.0},
        {"id": "disk_sata1", "name": "sata1 · MOCK SATA HDD 4TB", "value": 37.0},
        {"id": "disk_sata2", "name": "sata2 · MOCK SATA HDD 4TB", "value": 35.0},
        {"id": "sata_max", "name": "SATA max temp", "value": 37.0},
        {"id": "sata_avg", "name": "SATA avg temp", "value": 36.0},
    ],
}
CURVE0 = [[30, 30], [40, 40], [50, 55], [60, 65], [70, 85], [80, 100]]
CURVE1 = [[35, 30], [45, 45], [55, 60], [65, 80], [75, 100]]
CONFIG = {
    "poll_interval": 1,
    "active_mode": "full_speed",
    "refresh_seconds": 1,
    "auto_refresh": True,
    "temp_warn_c": 50,
    "temp_crit_c": 70,
    "zones": {
        "zone0": {"temp_source": "pkg", "curve": [list(p) for p in CURVE0]},
        "zone1": {"temp_source": "systin", "curve": [list(p) for p in CURVE1]},
    },
}


def read_token():
    path = os.path.join(VAR_DIR, "token")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _interp(curve, temp):
    if not curve:
        return None
    if temp <= curve[0][0]:
        return curve[0][1]
    if temp >= curve[-1][0]:
        return curve[-1][1]
    for (t1, d1), (t2, d2) in zip(curve, curve[1:]):
        if t1 <= temp <= t2 and t2 != t1:
            return d1 + (d2 - d1) * (temp - t1) / (t2 - t1)
    return curve[-1][1]


def mock_status():
    jitter = lambda v, n=2: v + random.randint(-n, n)
    temps = [{"id": t["id"], "name": t["name"],
              "value": jitter(t["value"], 1) if t["value"] is not None else None}
             for t in MOCK["temps"]]
    zones = {}
    for i, zone in enumerate(("zone0", "zone1")):
        cfgz = CONFIG["zones"][zone]
        temp = next((t["value"] for t in temps if t["id"] == cfgz["temp_source"]), None)
        target = _interp(cfgz["curve"], temp) if temp is not None else None
        zones[zone] = {
            "temp_source": cfgz["temp_source"],
            "temp": temp,
            "target_duty": int(round(target)) if target is not None else None,
            "last_written": MOCK["duties"][i],
            "curve": [list(p) for p in cfgz["curve"]],
            "fans": ["CPU_FAN1", "CPU_FAN2"] if zone == "zone0" else ["SYS_FAN3"],
            "rpm": [2200, 1800] if zone == "zone0" else [1300],
        }
    return {
        "ok": True,
        "supported": True,
        "active_mode": CONFIG["active_mode"],
        "fan_mode": MOCK["fan_mode"],
        "bmc_mode_byte": "01",
        "duties": list(MOCK["duties"]),
        "zones": zones,
        "fans": [{"name": f["name"], "rpm": jitter(f["rpm"], 40) if f["rpm"] else None}
                 for f in MOCK["fans"]],
        "temps": temps,
        "temp_sources": [{"id": t["id"], "name": t["name"]}
                         for t in temps if t["value"] is not None],
        "bmc": {"manufacturer": "Supermicro", "firmware": "1.74"},
        "ipmi_error": None,
        "ipmitool": "/var/packages/ipmifancontrol/target/bin/ipmitool",
        "spm_exec": True,
        "poll_interval": CONFIG["poll_interval"],
        "duration_ms": random.randint(3, 9),
        "uptime_s": 3600,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "IPMIFanDev/1.0"

    def log_message(self, fmt, *args):          # 安静一点
        sys.stderr.write("  %s\n" % (fmt % args))

    # ---- 静态文件 ----
    def _serve_static(self, rel):
        rel = urllib.parse.unquote(rel).lstrip("/")
        path = os.path.normpath(os.path.join(UI_DIR, rel))
        if not path.startswith(UI_DIR) or not os.path.isfile(path):
            self.send_error(404, "not found")
            return
        if path.endswith("index.html"):
            with open(path, "r", encoding="utf-8") as f:
                body = f.read().replace(TOKEN_PLACEHOLDER, read_token())
            body = body.encode("utf-8")
            ctype = "text/html; charset=utf-8"
        else:
            with open(path, "rb") as f:
                body = f.read()
            ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---- api.cgi ----
    def _api(self, method, query, body):
        if self.server.real:
            return self._api_real(method, query, body)

        form = urllib.parse.parse_qs(query, keep_blank_values=True)
        # 页面用 POST 表单提交，action / payload 都在 body 里（URL 不带 query），
        # 与 api.cgi 的解析顺序保持一致：query 优先，其次 body。
        body_form = {}
        if body:
            try:
                body_form = urllib.parse.parse_qs(body.decode("utf-8"), keep_blank_values=True)
            except (UnicodeDecodeError, ValueError):
                body_form = {}
        merged = dict(form)
        for key, value in body_form.items():
            merged.setdefault(key, value)

        action = (merged.get("action") or [""])[0]
        payload = {}
        if "payload" in merged:
            try:
                payload = json.loads(merged["payload"][0])
            except ValueError:
                payload = {}
        elif body:
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                payload = {}

        if action == "status":
            return mock_status()
        if action == "config":
            return {"ok": True, "config": CONFIG}
        if action == "bmc_reset":
            kind = (payload or {}).get("type") or "warm"
            if kind not in ("warm", "cold"):
                return {"error": "未知的复位类型：%s" % kind}
            return {"ok": True, "reset": kind,
                    "message": "Reset triggered via %s reset" % kind}
        if action == "config_put":
            for key in ("poll_interval", "refresh_seconds", "temp_warn_c", "temp_crit_c"):
                if key in payload:
                    try:
                        CONFIG[key] = max(0, int(float(payload[key])))
                    except (TypeError, ValueError):
                        return {"error": "%s 必须是整数" % key}
            if "auto_refresh" in payload:
                CONFIG["auto_refresh"] = bool(payload["auto_refresh"])
            if payload.get("active_mode") in ("standard", "full_speed", "optimal",
                                              "heavy_io", "curve"):
                CONFIG["active_mode"] = payload["active_mode"]
            zones = payload.get("zones")
            if isinstance(zones, dict):
                for zone in ("zone0", "zone1"):
                    if isinstance(zones.get(zone), dict):
                        CONFIG["zones"][zone].update(zones[zone])
            return {"ok": True, "config": CONFIG}
        if action == "set_mode":
            mode = payload.get("mode")
            if mode == "curve":
                CONFIG["active_mode"] = "curve"
                return {"ok": True, "active_mode": "curve"}
            if mode not in ("standard", "full_speed", "optimal", "heavy_io"):
                return {"error": "未知的风扇模式：%s" % mode}
            MOCK["fan_mode"] = mode
            CONFIG["active_mode"] = mode
            return {"ok": True, "active_mode": mode}
        if action == "set_duty":
            zone = int(payload.get("zone", -1))
            percent = int(payload.get("percent", -1))
            if zone not in (0, 1):
                return {"error": "zone 只能是 0 或 1"}
            if not 0 <= percent <= 100:
                return {"error": "percent 必须在 0-100 之间"}
            MOCK["duties"][zone] = percent
            return mock_status()
        return {"error": "unknown action: %s" % (action or "(empty)")}

    def _api_real(self, method, query, body):
        env = dict(os.environ)
        env.update({
            "REQUEST_METHOD": method,
            "QUERY_STRING": query,
            "CONTENT_LENGTH": str(len(body or b"")),
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "SYNOPKG_PKGVAR": VAR_DIR,
            "HTTP_X_IPMIFAN_TOKEN": read_token(),
            "PATH": env.get("PATH", "/usr/local/bin:/usr/bin:/bin:/sbin"),
        })
        proc = subprocess.run([sys.executable, os.path.join(UI_DIR, "api.cgi")],
                              input=body or b"", capture_output=True, env=env, timeout=60)
        raw = proc.stdout.decode("utf-8", "replace")
        head, _, payload = raw.partition("\r\n\r\n")
        try:
            return json.loads(payload)
        except ValueError:
            return {"error": "api.cgi 输出异常", "detail": (raw or proc.stderr.decode())[:400]}

    # ---- HTTP 入口 ----
    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path.rstrip("/") in ("", "/index.html"):
            self._serve_static("index.html")
        elif parsed.path == "/api.cgi":
            self._send_json(self._api("GET", parsed.query, b""))
        else:
            self._serve_static(parsed.path)

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        if parsed.path != "/api.cgi":
            self.send_error(404, "not found")
            return
        self._send_json(self._api("POST", parsed.query, body))

    def _send_json(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def main():
    ap = argparse.ArgumentParser(description="IPMI Fan Control 本地开发服务器")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--real", action="store_true", help="执行真实 api.cgi（需要 ipmitool）")
    args = ap.parse_args()

    os.makedirs(VAR_DIR, exist_ok=True)
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.real = args.real
    print("IPMI Fan Control dev server")
    print("  URL  : http://%s:%d/" % (args.host, args.port))
    print("  模式 : %s" % ("真实 api.cgi" if args.real else "模拟数据"))
    print("  静态 : %s" % UI_DIR)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
