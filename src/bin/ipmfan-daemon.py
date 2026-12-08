#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IPMI Fan Control daemon —— sysfs 实时读 + BMC/IPMI 控制 + 曲线调速。

为什么要有守护进程（对比纯 CGI 按需读）：
  · 显示读走 sysfs（nct6792 / coretemp / eth1）：微秒级、零 KCS 占用；
    IPMI 的 KCS 通道只承担「读模式/duty」（~30ms/轮）与「写」（~13ms/次），
    多窗口共享一份缓存，拥堵消失。
  · 曲线引擎常驻这里：温度源 + 曲线点插值出目标 duty，变化 ≥3% 才写 BMC
    （滞回防抖），窗口关掉后风扇仍按曲线走。
  · BMC 模式字节不动：实测 duty 写入在 standard/optimal/heavy_io/full_speed
    下都生效，曲线模式是纯软件调速。

架构（与 IP-Monitor-DSM 同形）：
  ui/index.html → api.cgi（鉴权 + 代理）→ unix socket → 本 daemon
                                        ├─ sysfs 读（风扇/温度）
                                        ├─ spm-exec → ipmitool（模式/duty/复位）
                                        └─ 曲线引擎（poll 循环）

运行：python3 ipmfan-daemon.py（start-stop-status 拉起；SYNOPKG_PKGVAR 指定数据目录）
"""
import json
import os
import re
import shlex
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler

PKG_NAME = "ipmifancontrol"
HERE = os.path.dirname(os.path.realpath(__file__))

IPMITOOL_CANDIDATES = ("/usr/bin/ipmitool", "/usr/local/bin/ipmitool")
SPM_EXEC_CANDIDATES = ("/usr/local/bin/spm-exec", "/usr/bin/spm-exec")

MODES = {"standard": 0x00, "full_speed": 0x01, "optimal": 0x02, "heavy_io": 0x04}
MODE_BY_HEX = {v: k for k, v in MODES.items()}

# 本板（SA6400 / Supermicro）实测映射：zone 驱动法验证
FAN_NAME_MAP = {"fan1": "SYS_FAN3", "fan2": "SYS_FAN1", "fan3": "CPU_FAN1",
                "fan4": "CPU_FAN2", "fan5": "SYS_FAN2"}
ZONE_FANS = {"zone0": ("CPU_FAN1", "CPU_FAN2"), "zone1": ("SYS_FAN3",)}

DEFAULT_CONFIG = {
    "poll_interval": 1,               # daemon 轮询间隔（秒）——sysfs 微秒级，1s 无压力
    "active_mode": "full_speed",      # standard|full_speed|optimal|heavy_io|curve
    "refresh_seconds": 1,             # 页面自动刷新（秒，客户端用）——读 daemon 内存缓存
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
CONFIG_LIMITS = {"poll_interval": (1, 3600),
                 "refresh_seconds": (1, 3600),
                 "temp_warn_c": (0, 120),
                 "temp_crit_c": (0, 150)}

START_TS = time.time()
RUNNING = True
STATE_LOCK = threading.Lock()
STATE = {"status": {"ok": True, "booting": True}}
LAST_WRITTEN = {}        # zone -> 最近一次引擎写入的 duty（滞回基准）
CFG = dict(DEFAULT_CONFIG)
CFG_MTIME = 0.0


# --------------------------------------------------------------------------- 路径
def var_dir():
    for candidate in (os.environ.get("IPMIFAN_VAR"),
                      os.environ.get("SYNOPKG_PKGVAR"),
                      "/var/packages/%s/var" % PKG_NAME):
        if candidate and os.path.isdir(candidate):
            return candidate
    return os.path.normpath(os.path.join(HERE, "..", "var"))


VAR = var_dir()
SOCK_PATH = os.path.join(VAR, "http", "ipmfan.sock")
LOG_PATH = os.path.join(VAR, "ipmfan-daemon.log")


def find_ipmitool():
    bundled = os.path.normpath(os.path.join(HERE, "..", "bin", "ipmitool"))
    for path in (bundled,) + IPMITOOL_CANDIDATES:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _direct_ipmi_ok():
    """udev 放行后套件用户可直读直写 /dev/ipmi0 → 免 spm-exec 提权。"""
    try:
        with open("/dev/ipmi0", "rb+") as f:
            return True
    except OSError:
        return False


DIRECT_IPMI = _direct_ipmi_ok()


def find_spm_exec():
    for path in SPM_EXEC_CANDIDATES:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


IPMITOOL = find_ipmitool()
SPM_EXEC = find_spm_exec()
NVME_CLI = "/usr/sbin/nvme"     # NVMe 盘温度（smartctl 6.5 读不了 NVMe log，0x4002）
SMARTCTL = "/usr/bin/smartctl"  # SATA 盘温度（attribute 194）


def log(line):
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 256 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), line))
    except OSError:
        pass


# --------------------------------------------------------------------------- 配置
def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))       # deep copy
    try:
        with open(os.path.join(VAR, "config.json"), "r", encoding="utf-8") as f:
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


def save_config(cfg):
    global CFG_MTIME
    path = os.path.join(VAR, "config.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    # 立即同步 mtime 基准：否则下一轮 reload_config_if_changed 会误判
    # 「配置被外部改过」而重载 + 弹出滞回基准（last_written 被清成 None）
    try:
        CFG_MTIME = os.path.getmtime(path)
    except OSError:
        pass


def sanitize_config(payload):
    """白名单 + 范围收敛 + 曲线校验（点按温度升序、duty 单调不下降）。"""
    global CFG, CFG_MTIME
    for key, (lo, hi) in CONFIG_LIMITS.items():
        if key in payload:
            try:
                CFG[key] = max(lo, min(hi, int(float(payload[key]))))
            except (TypeError, ValueError):
                raise ValueError("%s 必须是整数" % key)
    if "auto_refresh" in payload:
        CFG["auto_refresh"] = bool(payload["auto_refresh"])
    if payload.get("active_mode") in list(MODES) + ["curve"]:
        CFG["active_mode"] = payload["active_mode"]
    if CFG["temp_crit_c"] <= CFG["temp_warn_c"]:
        raise ValueError("危险温度必须高于告警温度")
    zones = payload.get("zones")
    if isinstance(zones, dict):
        for zone in ("zone0", "zone1"):
            if zone not in zones or not isinstance(zones[zone], dict):
                continue
            z = zones[zone]
            if isinstance(z.get("temp_source"), str) and z["temp_source"]:
                CFG["zones"][zone]["temp_source"] = z["temp_source"]
            if "curve" in z:
                curve = validate_curve(z["curve"])
                CFG["zones"][zone]["curve"] = curve
    save_config(CFG)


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


# --------------------------------------------------------------------------- sysfs
def _slug(label):
    """温度传感器 → 稳定 id：已知名特判，其余取小写去空格。"""
    special = {"Package id 0": "pkg", "PECI Agent 0": "peci",
               "MAC Temperature": "eth1"}
    if label in special:
        return special[label]
    m = re.match(r"Core\s+(\d+)", label)
    if m:
        return "core%s" % m.group(1)
    return re.sub(r"[^A-Za-z0-9]+", "", label).lower() or "temp"


def read_sysfs():
    """扫描 /sys/class/hwmon → 风扇（映射名）+ 温度（id/label/value）。

    所有 hwmon 设备的温度都收录（label → 稳定 id）；风扇目前只认 nct6792
    （本板实测：fan1=SYS_FAN3、fan3=Cpu_FAN1… 见 FAN_NAME_MAP）。
    """
    fans, temps = [], []
    try:
        entries = sorted(os.listdir("/sys/class/hwmon"))
    except OSError:
        return fans, temps

    def read_int(path):
        try:
            with open(path, encoding="utf-8") as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    for hw in entries:
        base = os.path.join("/sys/class/hwmon", hw)
        try:
            with open(os.path.join(base, "name"), encoding="utf-8") as f:
                name = f.read().strip()
        except OSError:
            continue

        if name == "nct6792":
            for i in range(1, 6):
                rpm = read_int(os.path.join(base, "fan%d_input" % i))
                if rpm is None:
                    continue
                fans.append({"name": FAN_NAME_MAP.get("fan%d" % i, "FAN%d" % i),
                             "rpm": rpm if rpm > 0 else None,
                             "raw": "fan%d" % i})

        # 温度：所有设备通用（label 决定 id；无 label 用 tempN）
        for i in range(1, 32):
            val = read_int(os.path.join(base, "temp%d_input" % i))
            if val is None:
                continue
            try:
                with open(os.path.join(base, "temp%d_label" % i), encoding="utf-8") as f:
                    label = f.read().strip()
            except OSError:
                label = ""
            if not label:
                label = "%s temp%d" % (name, i)
            temps.append({"id": _slug(label), "name": label,
                          "value": round(val / 1000.0, 1) if val > 0 else None})

    # 风扇排序：CPU 风扇在前、SYS 在后（同组按名称）
    fans.sort(key=lambda f: (0 if f["name"].startswith("CPU") else
                             1 if f["name"].startswith("SYS") else 2, f["name"]))

    # 温度排序：封装 → 各核 → 网卡 → 其余板载（稳定排序，组内保持扫描序）
    def _order(t):
        tid = t.get("id") or ""
        if tid == "pkg":
            return 0
        if tid.startswith("core"):
            return 1
        if tid == "eth1":
            return 2
        return 3
    temps.sort(key=_order)
    return fans, temps


# --------------------------------------------------------------------------- 硬盘
IPMI_INTERVAL = 5.0      # 轮询节奏：sysfs 每轮；IPMI 块内再分层缓存
DISK_INTERVAL = 60.0     # 盘温变化慢：每 60s 读一次 smart-log / attr194
MODE_INTERVAL = 30.0     # 模式字节：只在我们写或 BMC 侧变 → 低频
DUTY_INTERVAL = 15.0     # duty 回读：仅展示 → 低频
VRM_DISCOVER = 600.0     # VRM 传感器编号发现：sdr 全量枚举一次 640ms，缓存 10min
_DISK_CACHE = {"ts": -1e9, "disks": []}
_MODE_CACHE = {"ts": -1e9, "value": None}
_DUTY_CACHE = {"ts": -1e9, "value": [None, None]}
_VRM_CACHE = {"ts": -1e9, "value": {}}
_VRM_NUMS = {"ts": -1e9, "nums": {}}
_VRM_IDS = (("VRMCpu", "vrmcpu"), ("VRMAB", "vrmab"), ("VRMCD", "vrmcd"))
_IPMI_CACHE = {"ts": -1e9, "value": (None, [None, None], {}, None)}   # tick 结果缓存


def _parse_sata_temp(attr_line):
    """smartctl attr194 行 → 温度。优先 RAW 首 token，其次 VALUE。

    Seagate 的 VALUE 是归一化值（实测 SkyHawk VALUE=162 / RAW=37），
    所以 RAW 更可信；两者都超出 0-90°C 时放弃该盘。
    """
    tok = attr_line.split()
    for cand in (tok[9] if len(tok) > 9 else None, tok[3] if len(tok) > 3 else None):
        if not cand:
            continue
        m = re.match(r"^(\d+)", cand)
        if m and 0 < int(m.group(1)) <= 90:
            return float(int(m.group(1)))
    return None


def read_disks():
    """硬盘温度：NVMe 走 nvme smart-log，SATA/SAS 走 smartctl（属性 194）。

    设备名兼容三种命名：nvmeNn1（内核 nvme）、sataN（DSM 对直通卡的命名）、
    sdX（通用）。/dev/nvme* 与 /dev/sata* 多为 root-only，经 spm-exec 提权。
    返回 [{id, name, value}, ...]；无盘 / 读失败返回 []，不影响其余读数。
    """
    devs = []  # (id, dev, kind)
    try:
        for d in sorted(os.listdir("/sys/block")):
            m = re.match(r"(nvme\d+)n\d+$", d)
            if m and os.path.exists("/dev/" + m.group(1)):
                devs.append((m.group(1), "/dev/" + m.group(1), "nvme"))
            elif re.match(r"(sata\d+|sd[a-z]+)$", d) and os.path.exists("/dev/" + d):
                devs.append((d, "/dev/" + d, "sata"))
    except OSError:
        return []
    if not devs:
        return []

    parts = []
    for did, dev, kind in devs:
        if kind == "nvme":
            parts.append(
                "echo ==DISK_%s==\n"
                "%s id-ctrl %s 2>/dev/null | sed -n 's/^mn *: *//p' | head -1\n"
                "%s smart-log %s 2>/dev/null | awk '/^temperature/{print $3}'"
                % (did, shlex.quote(NVME_CLI), dev, shlex.quote(NVME_CLI), dev))
        else:
            parts.append(
                "echo ==DISK_%s==\n"
                "%s -i %s 2>/dev/null | sed -n 's/^Device Model: *//p' | head -1\n"
                "%s -A %s 2>/dev/null | grep -m1 '^194 '"
                % (did, shlex.quote(SMARTCTL), dev, shlex.quote(SMARTCTL), dev))
    def _scan(force_spm):
        try:
            text = _run_script("\n".join(parts), "硬盘扫描", force_spm=force_spm)
        except RuntimeError:
            return []
        sections = _split_sections(text)
        out = []
        for did, _dev, _kind in devs:
            lines = sections.get("DISK_" + did, "").splitlines()
            model = lines[0].strip() if lines else ""
            temp = _parse_sata_temp(lines[1]) if len(lines) > 1 else None
            if _kind == "nvme" and len(lines) > 1:
                try:
                    temp = float(lines[1].strip())
                except ValueError:
                    temp = None
            if temp is None:
                continue
            name = ("%s · %s" % (did, model)) if model else did
            out.append({"id": "disk_" + did, "name": name, "value": temp})
        return out

    # 直读优先；一条都读不到时提权重试（smartctl 的 SAT 层 SCSI ioctl 需 root）
    return _scan(False) or _scan(True)


# --------------------------------------------------------------------------- IPMI
def _run_script(script, what="脚本", force_spm=False):
    """执行整段 sh（直读可用时免提权），返回 stdout 文本；失败抛 RuntimeError。

    force_spm=True 强制 spm-exec 提权：smartctl/nvme 的部分 ioctl（SAT 层
    SCSI 透传）root-only，直读路读不全时由 read_disks 提权重试。
    """
    if DIRECT_IPMI and not force_spm:
        cmd = ["sh", "-c", script]
    elif SPM_EXEC:
        cmd = [SPM_EXEC, "sh", "-c", script]
    else:
        cmd = ["sh", "-c", script]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=25)
    except subprocess.TimeoutExpired:
        raise RuntimeError("%s 超时（25s）" % what)
    except OSError as exc:
        raise RuntimeError("无法执行%s：%s" % (what, exc))
    return proc.stdout.decode("utf-8", "replace")


def _split_sections(text):
    """按 ==TAG== 分节 → {tag: body}。"""
    marks = list(re.finditer(r"^==(\w+)==$", text, flags=re.M))
    sections = {}
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        sections[m.group(1)] = text[m.end():end].strip()
    return sections


def _run_ipmi(script):
    if not IPMITOOL:
        raise RuntimeError("未找到 ipmitool")
    return _run_script(script.replace("__IT__", shlex.quote(IPMITOOL)), "ipmitool")


def _first_byte(text):
    m = re.search(r"\b([0-9a-fA-F]{2})\b", text or "")
    return int(m.group(1), 16) if m else None


def _discover_vrm_nums():
    """sdr 全量枚举（一次性 640ms）→ {vid: 传感器编号}；缓存 10min。

    编号即 SDR id（VRMCpu=10h 等）；之后每轮按编号 raw 读，20ms/条。
    """
    try:
        text = _run_ipmi("__IT__ sdr type Temp 2>&1")
    except RuntimeError:
        return _VRM_NUMS["nums"]
    nums = {}
    for line in text.splitlines():
        if "|" not in line:
            continue
        name, _, rest = line.partition("|")
        parts = [p.strip() for p in rest.split("|")]
        for key, vid in _VRM_IDS:
            if key.lower() in name.lower() and parts and \
                    re.match(r"^[0-9a-fA-F]{1,2}h$", parts[0]):
                nums[vid] = int(parts[0][:-1], 16)
    if nums:
        _VRM_NUMS.update({"nums": nums, "ts": time.time()})
    return nums or _VRM_NUMS["nums"]


def read_ipmi_tick():
    """一次 spm-exec 读全 IPMI：模式字节（30s）/ 两 duty（15s）/ VRM 三传感器（每轮）。

    KCS 每往返 ≈20ms：sdr 全量枚举要 640ms，按编号读只要 20ms/条——
    故 VRM 用编号读保持实时，模式/duty 低频缓存（写入后强制刷新）。
    整 tick ≈130-240ms（原 sdr 路 ≈980ms）。失败保留旧缓存并带 err。
    """
    now = time.time()
    script = []
    if _MODE_CACHE["value"] is None or now - _MODE_CACHE["ts"] >= MODE_INTERVAL:
        script.append("echo ==M==\n__IT__ raw 0x30 0x45 0x00 2>&1")
    if _DUTY_CACHE["value"][0] is None or now - _DUTY_CACHE["ts"] >= DUTY_INTERVAL:
        script.append("echo ==D0==\n__IT__ raw 0x30 0x70 0x66 0x00 0x00 2>&1\n"
                      "echo ==D1==\n__IT__ raw 0x30 0x70 0x66 0x00 0x01 2>&1")
    nums = _VRM_NUMS["nums"]
    if not nums or now - _VRM_NUMS["ts"] >= VRM_DISCOVER:
        nums = _discover_vrm_nums()
    for vid in ("vrmcpu", "vrmab", "vrmcd"):
        if vid in nums:
            script.append("echo ==V%s==\n__IT__ raw 0x04 0x2D 0x%02x 2>&1"
                          % (vid.upper(), nums[vid]))
    if not script:
        return _MODE_CACHE["value"], _DUTY_CACHE["value"], _VRM_CACHE["value"], None
    try:
        text = _run_ipmi("\n".join(script))   # __IT__ 占位替换在 _run_ipmi 里
    except RuntimeError as exc:
        return (_MODE_CACHE["value"], _DUTY_CACHE["value"],
                _VRM_CACHE["value"], str(exc))
    sections = _split_sections(text)
    if "M" in sections:
        _MODE_CACHE.update({"ts": now, "value": _first_byte(sections["M"])})
    if "D0" in sections:
        _DUTY_CACHE.update({"ts": now, "value": [
            _first_byte(sections.get("D0", "")), _first_byte(sections.get("D1", ""))]})
    vrm = dict(_VRM_CACHE["value"])
    got = False
    for vid in ("vrmcpu", "vrmab", "vrmcd"):
        v = _first_byte(sections.get("V" + vid.upper(), ""))
        if v is not None:
            vrm[vid] = float(v)
            got = True
    if got:
        _VRM_CACHE.update({"ts": now, "value": vrm})
    return (_MODE_CACHE["value"], _DUTY_CACHE["value"], _VRM_CACHE["value"], None)


def _parse_vrm(text):
    """sdr type Temp 片段 → {vrmcpu: 37.0, ...}；解析不出的忽略。"""
    out = {}
    for line in (text or "").splitlines():
        if "|" not in line:
            continue
        name, _, rest = line.partition("|")
        m = re.search(r"(\d+(?:\.\d+)?)\s*degrees C", rest)
        if not m:
            continue
        for key, vid in _VRM_IDS:
            if key.lower() in name.lower():
                out[vid] = float(m.group(1))
    return out


def _vrm_temps(vrm):
    out = []
    for vid, name in (("vrmcpu", "VRMCpu Temp"), ("vrmab", "VRMAB Temp"),
                      ("vrmcd", "VRMCD Temp")):
        if vid in vrm:
            out.append({"id": vid, "name": name, "value": vrm[vid]})
    return out


def _disk_aggregates(temps):
    """SATA 盘汇总：最高 / 平均温度（也进温度源下拉）。无 SATA 盘返回 []。"""
    sata = [t["value"] for t in temps
            if t["value"] is not None and
            (t["id"].startswith("disk_sata") or t["id"].startswith("disk_sd"))]
    if not sata:
        return []
    return [{"id": "sata_max", "name": "SATA max temp", "value": round(max(sata), 1)},
            {"id": "sata_avg", "name": "SATA avg temp",
             "value": round(sum(sata) / len(sata), 1)}]


def write_duty(zone_index, percent):
    text = _run_ipmi("__IT__ raw 0x30 0x70 0x66 0x01 0x%02x 0x%02x 2>&1"
                     % (zone_index, percent))
    if re.search(r"error|unable|invalid|failed|denied|could not", text, re.I):
        raise RuntimeError("duty 写入失败：%s" % text.strip().splitlines()[0][:80])


def write_mode(mode_byte):
    text = _run_ipmi("__IT__ raw 0x30 0x45 0x01 0x%02x 2>&1" % mode_byte)
    if re.search(r"error|unable|invalid|failed|denied|could not", text, re.I):
        raise RuntimeError("模式写入失败：%s" % text.strip().splitlines()[0][:80])


def bmc_reset(kind):
    text = _run_ipmi("__IT__ mc reset %s 2>&1" % kind)
    if re.search(r"error|unable|invalid|failed|denied|could not", text, re.I):
        raise RuntimeError("BMC 复位失败：%s" % text.strip().splitlines()[0][:80])
    return text.strip()


_BMC_CACHE = {"value": None, "ts": 0.0}


def read_bmc_info():
    """mc info 缓存 60s（厂商 + 固件，展示用）。"""
    if _BMC_CACHE["value"] and time.time() - _BMC_CACHE["ts"] < 60:
        return _BMC_CACHE["value"]
    try:
        text = _run_ipmi("__IT__ mc info 2>&1")
    except RuntimeError:
        return _BMC_CACHE["value"]
    info = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k, v = k.strip(), v.strip()
        if k == "Manufacturer Name":
            info["manufacturer"] = v
        elif k == "Firmware Revision":
            info["firmware"] = v
    _BMC_CACHE.update({"value": info, "ts": time.time()})
    return info


# --------------------------------------------------------------------------- 曲线
def interp_duty(curve, temp):
    """分段线性插值；越界取端点。curve = [[temp, duty], ...] 已排序。"""
    if not curve:
        return None
    if temp <= curve[0][0]:
        return curve[0][1]
    if temp >= curve[-1][0]:
        return curve[-1][1]
    for (t1, d1), (t2, d2) in zip(curve, curve[1:]):
        if t1 <= temp <= t2:
            if t2 == t1:
                return d2
            return d1 + (d2 - d1) * (temp - t1) / (t2 - t1)
    return curve[-1][1]


def resolve_temp(temps, source_id):
    for t in temps:
        if t["id"] == source_id and t["value"] is not None:
            return t["value"]
    for t in temps:                      # 源不存在/无读数 → 第一个有读数的
        if t["value"] is not None:
            return t["value"]
    return None


def curve_step(temps):
    """active_mode=curve 时：每 zone 插值目标 duty，变化 ≥3% 才写 BMC。"""
    if CFG.get("active_mode") != "curve":
        return
    for zone in ("zone0", "zone1"):
        z = CFG["zones"].get(zone) or {}
        temp = resolve_temp(temps, z.get("temp_source", ""))
        if temp is None:
            continue
        try:
            target = interp_duty(z.get("curve") or [], temp)
        except (TypeError, ZeroDivisionError):
            continue
        if target is None:
            continue
        target = int(max(0, min(100, round(target))))
        last = LAST_WRITTEN.get(zone)
        if last is None or abs(target - last) >= 3:
            try:
                write_duty(int(zone[-1]), target)
                LAST_WRITTEN[zone] = target
                log("curve %s: %s°C → %d%%" % (zone, temp, target))
            except RuntimeError as exc:
                log("curve %s write failed: %s" % (zone, exc))


# --------------------------------------------------------------------------- 状态
def build_status(fans, temps, mode_byte, duties, ipmi_err, started):
    zone_info = {}
    for zone in ("zone0", "zone1"):
        z = CFG["zones"].get(zone) or {}
        temp = resolve_temp(temps, z.get("temp_source", ""))
        target = None
        if temp is not None and z.get("curve"):
            try:
                target = interp_duty(z["curve"], temp)
            except (TypeError, ZeroDivisionError):
                target = None
        fan_names = ZONE_FANS.get(zone, ())
        zone_info[zone] = {
            "temp_source": z.get("temp_source", ""),
            "temp": temp,
            "target_duty": int(round(target)) if target is not None else None,
            "last_written": LAST_WRITTEN.get(zone),
            "curve": z.get("curve") or [],
            "fans": list(fan_names),
            "rpm": [next((f["rpm"] for f in fans if f["name"] == n), None)
                    for n in fan_names],
        }
    supported = (mode_byte in MODE_BY_HEX) or bool(fans) or bool(temps)
    return {
        "ok": True,
        "supported": supported,
        "active_mode": CFG.get("active_mode"),
        "fan_mode": MODE_BY_HEX.get(mode_byte),
        "bmc_mode_byte": "%02x" % mode_byte if mode_byte is not None else None,
        "duties": duties,
        "zones": zone_info,
        "fans": fans,
        "temps": temps,
        "temp_sources": [{"id": t["id"], "name": t["name"]}
                         for t in temps if t["value"] is not None],
        "bmc": read_bmc_info(),
        "ipmi_error": ipmi_err,
        "ipmitool": IPMITOOL,
        "spm_exec": bool(SPM_EXEC),
        "direct_ipmi": DIRECT_IPMI,
        "poll_interval": CFG.get("poll_interval"),
        "duration_ms": int((time.time() - started) * 1000),
        "uptime_s": int(time.time() - START_TS),
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def publish(status):
    global STATE
    with STATE_LOCK:
        STATE = {"status": status}


def snapshot():
    with STATE_LOCK:
        return STATE["status"]


def poll_once():
    started = time.time()
    fans, temps = read_sysfs()
    # 分层缓存：sysfs 每轮都读（微秒级）；盘温 30s；IPMI 回读 5s（KCS 慢通道）
    if started - _DISK_CACHE["ts"] >= DISK_INTERVAL:
        _DISK_CACHE["ts"] = started
        _DISK_CACHE["disks"] = read_disks()
    temps = temps + _DISK_CACHE["disks"]
    if started - _IPMI_CACHE["ts"] >= IPMI_INTERVAL:
        _IPMI_CACHE["ts"] = started
        _IPMI_CACHE["value"] = read_ipmi_tick()
    mode_byte, duties, vrm, ipmi_err = _IPMI_CACHE["value"]
    temps = temps + _vrm_temps(vrm)         # VRM 三温度进表 + 温度源下拉
    temps = temps + _disk_aggregates(temps)  # SATA 最高 / 平均温度
    publish(build_status(fans, temps, mode_byte, duties, ipmi_err, started))
    curve_step(temps)
    return temps


def reload_config_if_changed():
    global CFG, CFG_MTIME
    path = os.path.join(VAR, "config.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return
    if mtime != CFG_MTIME:
        CFG = load_config()
        CFG_MTIME = mtime
        # 模式切换时以 BMC 回读值为滞回基准，避免首写乱跳
        for zone, idx in (("zone0", 0), ("zone1", 1)):
            LAST_WRITTEN.pop(zone, None)


# --------------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "IPMIFanDaemon/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8", "replace"))
        except ValueError:
            return {}

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/status":
            self._send(snapshot())
        elif path == "/config":
            self._send({"ok": True, "config": CFG})
        elif path == "/ping":
            self._send({"ok": True})
        else:
            self.send_error(404)

    def do_POST(self):
        path = self.path.split("?")[0]
        body = self._body()
        try:
            if path == "/set_mode":
                mode = body.get("mode")
                if mode == "curve":
                    CFG["active_mode"] = "curve"
                    save_config(CFG)
                    self._send({"ok": True, "active_mode": "curve"})
                elif mode in MODES:
                    write_mode(MODES[mode])
                    CFG["active_mode"] = mode
                    save_config(CFG)
                    self._send({"ok": True, "active_mode": mode})
                else:
                    self._send({"error": "未知的风扇模式：%s" % mode})
                _MODE_CACHE["ts"] = 0.0   # 写模式后立即回读
                _DUTY_CACHE["ts"] = 0.0
                poll_once()

            elif path == "/set_duty":
                try:
                    zone = int(body.get("zone", -1))
                    percent = int(body.get("percent", -1))
                except (TypeError, ValueError):
                    return self._send({"error": "zone / percent 必须是整数"})
                if zone not in (0, 1):
                    return self._send({"error": "zone 只能是 0 或 1"})
                if not 0 <= percent <= 100:
                    return self._send({"error": "percent 必须在 0-100 之间"})
                write_duty(zone, percent)
                LAST_WRITTEN["zone%d" % zone] = percent
                self._send({"ok": True})
                _DUTY_CACHE["ts"] = 0.0   # 写 duty 后立即回读
                poll_once()

            elif path == "/bmc_reset":
                kind = body.get("type") or "warm"
                if kind not in ("warm", "cold"):
                    return self._send({"error": "未知的复位类型：%s" % kind})
                message = bmc_reset(kind)
                self._send({"ok": True, "reset": kind,
                            "message": message or "Reset triggered via %s reset" % kind})

            elif path == "/config_put":
                sanitize_config(body)
                self._send({"ok": True, "config": CFG})
                poll_once()

            else:
                self.send_error(404)
        except (ValueError, RuntimeError) as exc:
            self._send({"error": str(exc)})
        except Exception as exc:
            self._send({"error": "内部错误：%s" % exc})


class UnixThreadingServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


# --------------------------------------------------------------------------- main
def main():
    global CFG, CFG_MTIME, RUNNING
    signal.signal(signal.SIGTERM, lambda *_: globals().__setitem__("RUNNING", False))
    signal.signal(signal.SIGINT, lambda *_: globals().__setitem__("RUNNING", False))

    CFG = load_config()
    try:
        CFG_MTIME = os.path.getmtime(os.path.join(VAR, "config.json"))
    except OSError:
        CFG_MTIME = 0.0

    os.makedirs(os.path.dirname(SOCK_PATH), exist_ok=True)
    if os.path.exists(SOCK_PATH):
        os.unlink(SOCK_PATH)
    server = UnixThreadingServer(SOCK_PATH, Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log("daemon started (pid %d, poll=%ss, mode=%s)"
        % (os.getpid(), CFG.get("poll_interval"), CFG.get("active_mode")))
    log("ipmi access: %s" % ("direct /dev/ipmi0 (udev)" if DIRECT_IPMI else "spm-exec"))

    # 启动即产一次状态
    poll_once()

    while RUNNING:
        deadline = time.time() + max(1, CFG.get("poll_interval", 5))
        while RUNNING and time.time() < deadline:
            time.sleep(0.5)
        if not RUNNING:
            break
        try:
            reload_config_if_changed()
            poll_once()
        except Exception as exc:                  # 循环兜底：绝不让 daemon 死掉
            log("poll error: %s" % exc)
            try:
                publish({"ok": False, "error": str(exc),
                         "ts": time.strftime("%Y-%m-%d %H:%M:%S")})
            except Exception:
                pass

    server.shutdown()
    try:
        os.unlink(SOCK_PATH)
    except OSError:
        pass
    log("daemon stopped")


if __name__ == "__main__":
    main()
