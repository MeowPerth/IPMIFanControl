#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IPMI Fan Control CGI（部署为 /webman/3rdparty/ipmifancontrol/api.cgi）

DSM 托管的同源 CGI，被应用窗口内的页面调用。1.0.0-0009 起职责调整为：
**鉴权 + daemon 代理**——读操作拿 daemon 的内存缓存（sysfs 实时数据，<5ms 返回），
写操作（模式/转速/BMC 复位）转给 daemon 执行；daemon 不在时优雅降级为直读
（旧行为：每次请求现跑 ipmitool，~200ms）。

协议：GET/POST，action=status|set_mode|set_duty|bmc_reset|config|config_put
输出：恒为 HTTP 200 + JSON，成败由 body 的 error 字段表达（规避 CGI Status 头兼容性）。
鉴权：① DSM 会话（官方 authenticate.cgi）② 安装期实例 token（请求头 / Cookie）。
"""
import http.client
import hmac
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import time
import urllib.parse

AUTH_CGI = "/usr/syno/synoman/webman/modules/authenticate.cgi"
SPM_EXEC_CANDIDATES = ("/usr/local/bin/spm-exec", "/usr/bin/spm-exec")
IPMITOOL_CANDIDATES = ("/usr/bin/ipmitool", "/usr/local/bin/ipmitool")
PKG_NAME = "ipmifancontrol"

MODES = {"standard": 0x00, "full_speed": 0x01, "optimal": 0x02, "heavy_io": 0x04}
MODE_BY_HEX = {v: k for k, v in MODES.items()}

# 本板（SA6400）实测映射：zone0 驱动 CPU_FAN1+CPU_FAN2，zone1 驱动 SYS_FAN3
ZONE_FANS = {"zone0": ("CPU_FAN1", "CPU_FAN2"), "zone1": ("SYS_FAN3",)}

DEFAULT_CONFIG = {
    "poll_interval": 5,
    "active_mode": "full_speed",
    "refresh_seconds": 10,
    "auto_refresh": True,
    "temp_warn_c": 50,
    "temp_crit_c": 70,
    "zones": {
        "zone0": {"temp_source": "pkg",
                  "curve": [[30, 30], [40, 40], [50, 55], [60, 65], [70, 85], [80, 100]]},
        "zone1": {"temp_source": "systin",
                  "curve": [[35, 30], [45, 45], [55, 60], [65, 80], [75, 100]]},
    },
}
CONFIG_LIMITS = {          # 字段 -> (最小, 最大)
    "poll_interval": (5, 3600),
    "refresh_seconds": (5, 3600),
    "temp_warn_c": (0, 120),
    "temp_crit_c": (0, 150),
}

HERE = os.path.dirname(os.path.realpath(__file__))
# 注意：页面经 /webman/3rdparty/ipmifancontrol 访问时，CGI 的 __file__ 是**软链路径**，
# 必须 realpath 才能找到 target/bin/ipmitool（软链目录的上级不是 target/）。
ACTION = [""]


# --------------------------------------------------------------------------- 输出
def _log(line):
    """请求日志（供 `start-stop-status log` 查看），超过 256 KiB 轮转一份。"""
    try:
        path = os.path.join(var_dir(), "api.log")
        if os.path.exists(path) and os.path.getsize(path) > 256 * 1024:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), line))
    except OSError:
        pass


def emit(obj):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    out = sys.stdout.buffer
    out.write(b"Content-Type: application/json; charset=utf-8\r\n")
    out.write(b"Cache-Control: no-store\r\n")
    out.write(b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n")
    out.write(body)
    _log("%s ok" % (ACTION[0] or "-"))


def fail(msg, detail=None):
    obj = {"error": msg}
    if detail:
        obj["detail"] = detail
    emit(obj)
    _log("%s error: %s" % (ACTION[0] or "-", str(msg).replace("\n", " ")[:200]))


# --------------------------------------------------------------------------- 路径
def var_dir():
    """套件数据目录：/var/packages/ipmifancontrol/var（本地调试时退化为 src/var）。"""
    for candidate in (os.environ.get("IPMIFAN_VAR"),
                      os.environ.get("SYNOPKG_PKGVAR"),
                      "/var/packages/%s/var" % PKG_NAME):
        if candidate and os.path.isdir(candidate):
            return candidate
    return os.path.normpath(os.path.join(HERE, "..", "var"))


def find_ipmitool():
    """优先用套件自带的 bin/ipmitool（与 target/ui/ 同级）。"""
    bundled = os.path.normpath(os.path.join(HERE, "..", "bin", "ipmitool"))
    for path in (bundled,) + IPMITOOL_CANDIDATES:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def find_spm_exec():
    for path in SPM_EXEC_CANDIDATES:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


# --------------------------------------------------------------------------- daemon 代理
class UnixConn(http.client.HTTPConnection):
    """到 daemon unix socket 的连接（AF_UNIX）。"""

    def __init__(self, path, timeout=30):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


def daemon_call(method, path, body=None):
    """向 daemon 发请求，返回解析后的 JSON；连不上抛 OSError（调用方降级）。"""
    sock = os.path.join(var_dir(), "http", "ipmfan.sock")
    conn = UnixConn(sock)
    headers = {"Connection": "close"}
    payload = None
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(payload))
    conn.request(method, path, body=payload, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return json.loads(data.decode("utf-8", "replace"))


# --------------------------------------------------------------------------- 鉴权
def _cookie_token():
    cookies = os.environ.get("HTTP_COOKIE", "") or ""
    m = re.search(r"(?:^|;\s*)ipmifan_token=([0-9a-fA-F]{16,})", cookies)
    return m.group(1) if m else ""


def token_ok():
    """实例 token 兜底通道（安装期注入页面，请求头或 Cookie 二选一）。"""
    path = os.path.join(var_dir(), "token")
    try:
        with open(path, "r", encoding="utf-8") as f:
            expect = f.read().strip()
    except OSError:
        return False
    if not expect:
        return False
    got = (os.environ.get("HTTP_X_IPMIFAN_TOKEN", "") or "").strip() or _cookie_token()
    return bool(got) and hmac.compare_digest(got, expect)


def session_user():
    """官方机制：CGI 环境里执行 authenticate.cgi；有输出=已登录用户名。"""
    env = dict(os.environ)
    xff = os.environ.get("HTTP_X_FORWARDED_FOR", "")
    if xff:                     # 反代入口下还原真实客户端 IP，否则会话必然对不上
        real = xff.split(",")[0].strip()
        if real:
            env["REMOTE_ADDR"] = real
    if not os.access(AUTH_CGI, os.X_OK):
        return None
    try:
        p = subprocess.run([AUTH_CGI], capture_output=True, timeout=10, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout.decode("utf-8", "replace").strip() or None


def authorized():
    return token_ok() or bool(session_user())


# --------------------------------------------------------------------------- IPMI（降级直读路径）
READ_ALL = """\
echo '==FAN_MODE=='
__IPMITOOL__ raw 0x30 0x45 0x00 2>&1
echo '==DUTY_0=='
__IPMITOOL__ raw 0x30 0x70 0x66 0x00 0x00 2>&1
echo '==DUTY_1=='
__IPMITOOL__ raw 0x30 0x70 0x66 0x00 0x01 2>&1
echo '==FAN_SDR=='
__IPMITOOL__ sdr type Fan 2>&1
echo '==TEMP_SDR=='
__IPMITOOL__ sdr type Temp 2>&1
echo '==MC_INFO=='
__IPMITOOL__ mc info 2>&1
"""

SET_ERROR_RE = re.compile(r"error|unable|invalid|failed|denied|unsupported|could not|no such file", re.I)


def _sections(script):
    """执行一段 sh 脚本，按 ==TAG== 标记切块（一次调用完成设置+全部读取）。"""
    ipmitool = find_ipmitool()
    if not ipmitool:
        raise RuntimeError("未找到 ipmitool：套件 bin/ipmitool 缺失或不可执行")
    body = script.replace("__IPMITOOL__", shlex.quote(ipmitool))
    spm = find_spm_exec()
    cmd = [spm, "sh", "-c", body] if spm else ["sh", "-c", body]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=25)
    except subprocess.TimeoutExpired:
        raise RuntimeError("ipmitool 执行超时（25s）：BMC 可能无响应")
    except OSError as exc:
        raise RuntimeError("无法启动 ipmitool：%s" % exc)

    text = proc.stdout.decode("utf-8", "replace").replace("\r", "")
    marks = list(re.finditer(r"^==([A-Z0-9_]+)==$", text, flags=re.M))
    out = {}
    for i, m in enumerate(marks):
        start = m.end()
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out[m.group(1)] = text[start:end].strip()
    if not out:
        raise RuntimeError("ipmitool 无输出：请在 SimplePermissionManager 中授权本套件以 root 权限运行")
    return out, ipmitool, bool(spm)


def _first_byte(text):
    m = re.search(r"\b([0-9a-fA-F]{2})\b", text or "")
    return int(m.group(1), 16) if m else None


def _parse_sdr(text, unit_pattern):
    """解析 `ipmitool sdr` 的竖线表格：第 1 列是名称，含单位的列是读数。"""
    rows = []
    for line in (text or "").splitlines():
        line = line.strip()
        if "|" not in line:
            continue
        cols = [c.strip() for c in line.split("|")]
        if len(cols) < 2 or not cols[0]:
            continue
        reading = ""
        for col in cols[1:]:
            if re.search(unit_pattern, col, flags=re.I):
                reading = col
                break
        if not reading:                       # 无读数（na / 未就绪）
            rows.append((cols[0], None))
            continue
        m = re.search(r"-?\d+(?:\.\d+)?", reading)
        rows.append((cols[0], float(m.group()) if m else None))
    return rows


def _parse_mc_info(text):
    """从 `ipmitool mc info` 取厂商 / 固件版本，供「运行环境」卡展示。"""
    out = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if key == "Manufacturer Name":
            out["manufacturer"] = value
        elif key == "Firmware Revision":
            out["firmware"] = value
    return out


def read_all(set_cmd=""):
    started = time.time()
    script = ("echo '==SET=='\n" + set_cmd + "\n" if set_cmd else "") + READ_ALL
    sec, ipmitool, spm = _sections(script)

    set_msg = (sec.get("SET") or "").strip()
    if set_msg and SET_ERROR_RE.search(set_msg):
        raise RuntimeError("IPMI 命令执行失败：%s" % set_msg.splitlines()[0])

    mode_byte = _first_byte(sec.get("FAN_MODE", ""))
    duties = [_first_byte(sec.get("DUTY_0", "")), _first_byte(sec.get("DUTY_1", ""))]

    fans = [{"name": name,
             "rpm": int(rpm) if rpm is not None else None}
            for name, rpm in _parse_sdr(sec.get("FAN_SDR", ""), r"\bRPM\b")]
    temps = [{"name": name, "value": round(val, 1)}
             for name, val in _parse_sdr(sec.get("TEMP_SDR", ""), r"degrees?\s*C|°C")
             if val is not None]

    cfg = load_config()
    return {
        "ok": True,
        "supported": mode_byte in MODE_BY_HEX or bool(fans),
        "active_mode": cfg.get("active_mode"),
        "fan_mode": MODE_BY_HEX.get(mode_byte),
        "bmc_mode_byte": "%02x" % mode_byte if mode_byte is not None else None,
        "duties": duties,
        "zones": _fallback_zones(cfg, fans, temps),
        "fans": fans,
        "temps": temps,
        "temp_sources": [],                    # 降级路径不枚举 sysfs id
        "bmc": _parse_mc_info(sec.get("MC_INFO", "")),
        "ipmi_error": None,
        "ipmitool": ipmitool,
        "spm_exec": spm,
        "poll_interval": cfg.get("poll_interval"),
        "duration_ms": int((time.time() - started) * 1000),
        "uptime_s": None,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _fallback_zones(cfg, fans, temps):
    """daemon 不在时的降级 zones：曲线/温度源来自配置，实时值尽力而为。"""
    out = {}
    for zone in ("zone0", "zone1"):
        z = (cfg.get("zones") or {}).get(zone) or {}
        fan_names = ZONE_FANS[zone]
        rpm = [next((f["rpm"] for f in fans if f["name"] == n), None)
               for n in fan_names]
        out[zone] = {"temp_source": z.get("temp_source", ""),
                     "temp": temps[0]["value"] if temps else None,
                     "target_duty": None,
                     "last_written": None,
                     "curve": z.get("curve") or [],
                     "fans": list(fan_names),
                     "rpm": rpm}
    return out


# --------------------------------------------------------------------------- 配置
def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(os.path.join(var_dir(), "config.json"), "r", encoding="utf-8") as f:
            stored = json.load(f)
        if isinstance(stored, dict):
            for key, value in stored.items():
                if key == "zones" and isinstance(value, dict):
                    for zone in ("zone0", "zone1"):
                        if isinstance(value.get(zone), dict):
                            cfg["zones"][zone].update(value[zone])
                elif key in cfg:
                    cfg[key] = value
    except (OSError, ValueError):
        pass
    return cfg


def validate_curve(points):
    if not isinstance(points, list) or not points:
        raise ValueError("曲线至少需要一个点")
    out = []
    for p in points:
        if not isinstance(p, (list, tuple)) or len(p) != 2:
            raise ValueError("曲线点必须是 [温度, 占空比]")
        t, d = float(p[0]), float(p[1])
        if not 0 <= t <= 120:
            raise ValueError("温度点超出 0-120°C：%s" % t)
        if not 0 <= d <= 100:
            raise ValueError("占空比超出 0-100%%：%s" % d)
        out.append([t, d])
    out.sort(key=lambda x: x[0])
    for (t1, d1), (t2, d2) in zip(out, out[1:]):
        if d2 < d1:
            raise ValueError("曲线必须随温度单调不下降（%s°→%s° 处下降）" % (t1, t2))
    return out


def sanitize_config(payload):
    """白名单 + 范围收敛；危险温度必须高于告警温度；曲线单调不下降。"""
    cfg = load_config()
    for key, (lo, hi) in CONFIG_LIMITS.items():
        if key in payload:
            try:
                cfg[key] = max(lo, min(hi, int(float(payload[key]))))
            except (TypeError, ValueError):
                raise ValueError("%s 必须是整数" % key)
    if "auto_refresh" in payload:
        cfg["auto_refresh"] = bool(payload["auto_refresh"])
    if payload.get("active_mode") in list(MODES) + ["curve"]:
        cfg["active_mode"] = payload["active_mode"]
    if cfg["temp_crit_c"] <= cfg["temp_warn_c"]:
        raise ValueError("危险温度必须高于告警温度")
    zones = payload.get("zones")
    if isinstance(zones, dict):
        for zone in ("zone0", "zone1"):
            if not isinstance(zones.get(zone), dict):
                continue
            z = zones[zone]
            if isinstance(z.get("temp_source"), str) and z["temp_source"]:
                cfg["zones"][zone]["temp_source"] = z["temp_source"]
            if "curve" in z:
                cfg["zones"][zone]["curve"] = validate_curve(z["curve"])
    save_config(cfg)
    return cfg


def save_config(cfg):
    path = os.path.join(var_dir(), "config.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return cfg


# --------------------------------------------------------------------------- 主流程
def read_body():
    try:
        length = int(os.environ.get("CONTENT_LENGTH", "0") or 0)
    except ValueError:
        length = 0
    return sys.stdin.buffer.read(length) if length else b""


def parse_payload(raw, form):
    """兼容 JSON body 与表单 payload=<json> 两种提交方式。"""
    ctype = (os.environ.get("CONTENT_TYPE", "") or "").lower()
    if raw:
        if "json" in ctype:
            try:
                return json.loads(raw.decode("utf-8", "replace"))
            except ValueError:
                raise ValueError("请求体不是合法 JSON")
        parsed = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        if "payload" in parsed:
            try:
                return json.loads(parsed["payload"][0])
            except ValueError:
                raise ValueError("payload 不是合法 JSON")
        return {k: v[0] for k, v in parsed.items()}
    if "payload" in form:
        try:
            return json.loads(form["payload"][0])
        except ValueError:
            raise ValueError("payload 不是合法 JSON")
    return {k: v[0] for k, v in form.items()}


def direct_route(action, method, payload):
    """daemon 不可用时的降级：现跑 ipmitool（0009 之前的行为）。"""
    if action == "status":
        emit(read_all())
    elif action == "config":
        emit({"ok": True, "config": load_config()})
    elif action == "config_put":
        if method != "POST":
            return fail("method not allowed")
        emit({"ok": True, "config": sanitize_config(payload or {})})
    elif action == "set_mode":
        if method != "POST":
            return fail("method not allowed")
        mode = (payload or {}).get("mode")
        if mode == "curve":
            cfg = load_config()
            cfg["active_mode"] = "curve"
            save_config(cfg)
            emit(read_all())
        elif mode in MODES:
            cfg = load_config()
            cfg["active_mode"] = mode
            save_config(cfg)
            emit(read_all("__IPMITOOL__ raw 0x30 0x45 0x01 0x%02x 2>&1" % MODES[mode]))
        else:
            fail("未知的风扇模式：%s" % mode)
    elif action == "set_duty":
        if method != "POST":
            return fail("method not allowed")
        try:
            zone = int((payload or {}).get("zone", 0))
            percent = int((payload or {}).get("percent", 0))
        except (TypeError, ValueError):
            return fail("zone / percent 必须是整数")
        if zone not in (0, 1):
            return fail("zone 只能是 0 或 1")
        if not 0 <= percent <= 100:
            return fail("percent 必须在 0-100 之间")
        emit(read_all("__IPMITOOL__ raw 0x30 0x70 0x66 0x01 0x%02x 0x%02x 2>&1"
                      % (zone, percent)))
    elif action == "bmc_reset":
        if method != "POST":
            return fail("method not allowed")
        kind = (payload or {}).get("type") or "warm"
        if kind not in ("warm", "cold"):
            return fail("未知的复位类型：%s" % kind)
        sec, _, _ = _sections("__IPMITOOL__ mc reset %s 2>&1" % kind)
        msg = (sec.get("RESET") or "").strip()
        if msg and SET_ERROR_RE.search(msg):
            return fail("BMC 复位失败：%s" % msg.splitlines()[0])
        emit({"ok": True, "reset": kind,
              "message": msg or "Reset triggered via %s reset" % kind})


def daemon_route(action, method, payload):
    """把请求转给 daemon；返回 True=已处理，False=daemon 不可达。"""
    routes = {
        "status":     ("GET", "/status", None),
        "config":     ("GET", "/config", None),
        "config_put": ("POST", "/config_put", "all"),
        "set_mode":   ("POST", "/set_mode", "all"),
        "set_duty":   ("POST", "/set_duty", "all"),
        "bmc_reset":  ("POST", "/bmc_reset", "all"),
    }
    route = routes.get(action)
    if not route:
        return False
    m, path, body_mode = route
    body = payload if body_mode == "all" else None
    try:
        emit(daemon_call(m, path, body))
        return True
    except (OSError, http.client.HTTPException, ValueError):
        return False


def main():
    method = os.environ.get("REQUEST_METHOD", "GET").upper()
    form = urllib.parse.parse_qs(os.environ.get("QUERY_STRING", ""), keep_blank_values=True)

    # 请求体只读一次：页面用 POST + 表单（action/payload 都在 body 里，URL 不带 query），
    # 所以 action 必须同时从 query 与 body 取，否则会误报 unknown action。
    raw = read_body() if method == "POST" else b""
    body_form = {}
    if raw:
        try:
            body_form = urllib.parse.parse_qs(raw.decode("utf-8", "replace"),
                                              keep_blank_values=True)
        except (UnicodeDecodeError, ValueError):
            body_form = {}
    merged = dict(form)
    for key, value in body_form.items():
        merged.setdefault(key, value)

    action = (merged.get("action") or [""])[0]
    ACTION[0] = action or "-"

    allowed = ("status", "set_mode", "set_duty", "bmc_reset", "config", "config_put")
    if action not in allowed:
        fail("unknown action: %s" % (action or "(empty)"))
        return

    if not authorized():
        fail("unauthorized")
        return

    try:
        payload = parse_payload(raw, merged) if action in ("set_mode", "set_duty",
                                                           "config_put", "bmc_reset") else {}
        if not isinstance(payload, dict):
            return fail("payload 必须是对象")
        if daemon_route(action, method, payload):
            return
        direct_route(action, method, payload)
    except (ValueError, RuntimeError) as exc:
        fail(str(exc))
    except Exception as exc:                  # 兜底：绝不把 500/堆栈抛给页面
        fail("内部错误：%s" % exc)


if __name__ == "__main__":
    main()
