# 架构与流程示例

## 组件总览

```
┌──────────────────────────────── DSM 桌面 ────────────────────────────────┐
│  磁贴 MeowPerth.IPMIFanControl.AppInstance                               │
│   └─ 应用窗口（Ext JS，src/ui/dsm-wrapper.js 注册）                       │
│       └─ iframe → /webman/3rdparty/ipmifancontrol/index.html             │
│            │   fetch api.cgi?action=status | set_mode | set_duty |       │
│            │            bmc_reset | config | config_put                  │
└────────────┼─────────────────────────────────────────────────────────────┘
             ▼
┌──────────────────────────────── api.cgi（DSM nginx CGI）─────────────────┐
│  ① 鉴权：X-IPMIFan-Token 头 / Cookie → 官方 authenticate.cgi 会话         │
│  ② daemon 在 → 经 unix socket 代理（var/http/ipmfan.sock，0770）          │
│     daemon 不在 → 降级：直接 spm-exec ipmitool 读（0009 前的老路）        │
└────────────┬─────────────────────────────────────────────────────────────┘
             ▼ unix socket
┌──────────────────────────────── ipmfan-daemon.py（常驻）─────────────────┐
│  轮询循环（poll_interval，默认 1s）：                                     │
│   ├─ read_sysfs()        每轮   /sys/class/hwmon：nct6792 风扇/温度、     │
│   │                                 coretemp 每核、eth0 网卡（µs 级）     │
│   ├─ read_disks()        每 30s nvme smart-log / smartctl -A（盘温慢变）  │
│   ├─ read_mode_duties()  每 5s   raw 0x30 0x45/0x70 + sdr type Temp|VRM  │
│   │                     （KCS 慢通道；写后立即强制刷新）                  │
│   ├─ _disk_aggregates()  SATA 最高/平均；_vrm_temps() 并入 temps          │
│   ├─ publish(build_status())  → 内存快照（UI 读 <5ms，不碰硬件）          │
│   └─ curve_step(temps)   曲线模式：分段线性插值 → 变化 ≥3% 才写 BMC       │
│  config.json mtime 热加载；SIGTERM → 20s → KILL（start-stop-status）      │
└──────┬───────────────┬───────────────┬───────────────┬───────────────────┘
       ▼               ▼               ▼               ▼
  hwmon sysfs     spm-exec →        smartctl /      var/（数据目录）
  nct6792 /       ipmitool          nvme CLI        config.json · token ·
  coretemp /      (/dev/ipmi0       （SATA/NVMe     日志 · PID · socket
  eth0            → BMC）           盘）
```

## 流程示例（SA6400 实机数值）

### 例 1 · 状态读（1s 一跳，读内存不读硬件）

```
tick(): nextIn→0 → fetchStatus()
  → nginx 起 api.cgi → 会话鉴权过 → unix socket /status
  ← daemon publish 的快照：
      temps:  pkg 45°C, core1 36°C …, eth0 61°C, systin 28°C …
      disks:  sata1 38°C …, nvme0 37°C …
      vrm:    vrmcpu 37, vrmab 40, vrmcd 23
      duties: [43, 36]（BMC 回读）
  → renderStatus(): tempNames 改名（CPU 封装温度 / 核心 N …）→ 瀑布表
  → renderCurveLive(): 实时条 "Package id 0 45°C → 目标 48%"
  端到端 <10ms —— KCS 完全不参与
```

### 例 2 · 曲线写（滞回防抖）

```
poll_once → curve_step:
  zone0 源 pkg=45°C → interp([[30,30],[40,40],[50,55],[60,65],[70,85],[80,100]]) = 48%
  last_written=43 → |48-43| = 5 ≥ 3 → 写：
      spm-exec sh -c "ipmitool raw 0x30 0x70 0x66 0x01 0x00 0x30"
      → BMC → 风扇 PWM；LAST_WRITTEN[zone0]=48
  下一轮 39°C → 39%：|39-48|=9 ≥ 3 → 再写
  再下一轮 40°C → 40%：|40-39|=1 < 3 → 跳过（滞回：不跟着抖动写）
```

### 例 3 · 配置页改曲线（热加载，不重启）

```
保存曲线 → api config_put {zones:{zone1:{curve:[[40,25],…]}}}
  → daemon sanitize：按温度排序 + 单调不下降校验 + 范围收敛
  → 写 config.json（原子：tmp + replace）
  → mtime 变 → 下一轮 reload_config_if_changed：CFG 更新 + 滞回基准清空
  → curve_step 立即用新曲线 —— 全程无重启
```

### 例 4 · 切模式 / 手动转速

```
点「全速」 → api set_mode {mode:full_speed}
  → daemon write_mode(0x01)：raw 0x30 0x45 0x01 0x01
  → CFG 落盘 + IPMI 缓存作废（_IPMI_CACHE.ts=0）
  → 本轮 poll_once 重读模式字节回显 → 按钮高亮
点「应用转速」 → api set_duty {zone:0, percent:80}
  → raw 0x30 0x70 0x66 0x01 0x00 0x50 → LAST_WRITTEN=80 → 立即回读
```

### 例 5 · 降级链

```
daemon 没跑        → api.cgi 直接 spm-exec ipmitool（老路，~200ms，功能全）
无 /dev/ipmi0      → status.ipmi_error → 横幅提示（sysfs 部分仍工作）
spm-exec 未授权    → status.spm_exec=false → 横幅提示授权
BMC 复位中（30-60s）→ IPMI 读失败 → ipmi_error；页面轮询自动恢复
无 SATA/NVMe 盘    → read_disks()=[] → 硬盘卡显示空行文案
```

## 数据归属

| 位置 | 归属 | 说明 |
|---|---|---|
| `var/config.json` | daemon | 唯一写者；UI 经 config_put；外部改文件靠 mtime 热加载 |
| `var/token` | installer | 安装期生成，注入页面作会话兜底 |
| `var/http/ipmfan.sock` | daemon | 0770，仅套件用户可连 |
| `var/ipmfan-daemon.log` | daemon | 256KiB 轮转 |
| 内存快照（STATE） | daemon | UI 一切读的都是它；daemon 重启后首帧补齐 |
