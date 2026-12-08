# IPMI Fan Control（群晖 DSM 7 套件）

通过 IPMI 读取服务器风扇转速与温度、切换超微（Supermicro）风扇模式、并按**温度曲线**
自动调速的 Synology DSM 7 原生套件。套件中心手动安装后，DSM 桌面出现 **IPMI 风扇控制**
磁贴，点击以 **DSM 原生应用窗口**打开（可拖动、可调大小、可最大化，与 File Station 同形态），
所有操作在窗口内完成——无需 SSH、无需 Docker、无需改环境变量。

> 本套件的工程结构与界面风格与 [IP-Monitor-DSM](https://github.com/MeowPerth/IP-Monitor-DSM) 对齐：
> 同一套 `src/ + spk/` 目录骨架、同一套 DSM 原生窗口注册方式、同一套明暗主题设计令牌、
> 同一套「CGI → unix socket → daemon」架构。

## 预览

| 状态页 | 配置页 |
|---|---|
| ![状态页](docs/screenshots/status.png) | ![配置页](docs/screenshots/config.png) |

深色主题（跟随 DSM / 系统外观）：

![深色主题](docs/screenshots/status-dark.png)

曲线模式：状态页显示实时目标占空比，配置页编辑曲线：

![曲线模式](docs/screenshots/curve.png)

## 功能

- **原生应用窗口**：DSM 桌面磁贴 + 窗口内嵌 UI，不新开网页
- **常驻 daemon（1.0.0-0009 起）**：sysfs 实时读转速/温度（微秒级、零 KCS 占用），
  窗口读内存缓存**即时返回**；多窗口共享一份缓存，KCS 拥堵消失
- **五种风扇模式**：Standard / Full Speed / Optimal / Heavy I/O 一键切换，
  外加 **Curve（曲线）**——软件按温度曲线自动调速
- **曲线调速**：每个 Zone 独立曲线（温度→占空比映射，分段线性插值）+ 独立温度源选择
  （CPU Package / 每核心 / SYSTIN / CPUTIN / AUXTIN×4 / PECI / PCH / 网卡，共 18 个可选）；
  daemon 每轮询计算目标 duty，**变化 ≥3% 才写 BMC**（滞回防抖）；窗口关掉后风扇仍按曲线走
- **自定义转速**：Full Speed 模式下分别设置 Zone 0（CPU_FAN1+CPU_FAN2）与
  Zone 1（SYS_FAN3）转速百分比
- **温度阈值**：告警 / 危险阈值可配置，读数按阈值着色（默认 50 °C / 70 °C）
- **硬盘温度（1.0.0-0010 起）**：NVMe 走 `nvme smart-log`、SATA/SAS 走 `smartctl` 属性 194
  （兼容 DSM 的 `sataN` 命名——直通卡接硬盘架时盘符是 `sata1…` 而非 `sdX`），
  与传感器一起显示在温度表，也可在曲线编辑器里选作曲线温度源
  （`/dev/ipmi0`、`/dev/nvme*`、`/dev/sata*` 经 udev 规则放行给套件用户直读；
  无规则时回退 spm-exec 提权）
- **1s 实时刷新（1.0.0-0011 起）**：温度/转速走 sysfs（微秒级），默认每秒刷新；
  分层缓存——盘温 30s 一次、IPMI 回读 5s 一次（KCS 是慢通道），写入后立即强制回读
- **零暴露端口**：不监听任何 TCP 端口；daemon 走 unix socket
- **双通道认证**：DSM 会话（官方 `authenticate.cgi`）+ 安装期实例 token 兜底
- **优雅降级**：daemon 不在时 `api.cgi` 回退为直读 ipmitool（旧行为）
- **UI**：状态/配置分页、明暗主题、中英文自适应、自动刷新与倒计时、可视化曲线编辑器

## 安装

1. 下载 [Releases](https://github.com/MeowPerth/IPMIFanControl/releases) 中的 `.spk`
2. 先在套件中心安装 [SimplePermissionManager](https://synopackage.com/simplepermissionmanager/)
   （本套件需要以 root 身份执行 `ipmitool` 访问 BMC）
3. 套件中心 → 右上角「手动安装」→ 选择该文件
4. 提示「发布者未经 Synology 验证」属正常（未申请官方签名），继续安装
5. 在 SimplePermissionManager 中授权 **IPMI 风扇控制** 以 root 权限启动
6. 安装完成后，DSM 主菜单出现 **IPMI 风扇控制**，点击即可打开

> 若磁贴行为异常或窗口空白，注销并重新登录 DSM 刷新主菜单缓存。

> **已验证环境**：DSM 7.4.0（SA6400 / epyc7002，Supermicro BMC 固件 1.74）。实测通过：
> 风扇与温度读取（sysfs + IPMI 双通道）、五种模式切换、Zone 0/1 转速写入、
> 曲线引擎自动调速（含滞回）、BMC 热/冷复位、DSM 原生窗口加载、升级保留配置与 token、
> 未登录请求拦截、SPM 提权链路、daemon 启停与降级。

## 使用

- **状态页**：顶部显示连接状态与自动刷新倒计时；「风扇模式」**五个**按钮一键切换
  - 选中 **全速（Full Speed）** 时展开 Zone 0 / Zone 1 转速滑杆，点「应用转速」写入 BMC
  - 选中 **曲线（Curve）** 时展开曲线编辑器：每个 Zone 可选**温度源**（下拉列出全部
    有读数的传感器）、编辑曲线点（加点 / 删点 / 保存），右侧实时显示
    「当前温度 → 目标占空比」；daemon 按曲线自动写 BMC，无需手动干预
  - 下方两栏列出风扇名称/转速（横条为相对转速）与温度传感器读数（按阈值着色）
- **配置页**：自动刷新间隔与**后台轮询间隔**（≥1 s；默认 1 s——sysfs 读取微秒级）、
  温度告警/危险阈值、**BMC 控制**（热/冷复位，页面内自动轮询等待恢复）、
  运行环境（BMC 厂商与固件、ipmitool 路径、spm-exec 就绪、上次读取耗时、daemon 运行时长）
- 配置保存后 daemon 热加载（mtime 检测），无需重启套件

| 模式 | IPMI 值 / 行为 | 说明 |
|---|---|---|
| Standard（标准） | `0x00` | BMC 默认自动调速 |
| Full Speed（全速） | `0x01` | 配合滑杆手动指定各 Zone 占空比 |
| Optimal（静音） | `0x02` | BMC 优先静音曲线 |
| Heavy I/O（重IO） | `0x04` | BMC 高负载曲线 |
| **Curve（曲线）** | 软件 | 不动 BMC 模式字节，daemon 按温度曲线写 duty |

> 实测：duty 写入在四种 BMC 模式下都生效，因此曲线模式是纯软件调速，不依赖模式字节。

## 工作原理

> 完整组件图 + 五个流程示例（状态读 / 曲线写 / 配置热加载 / 切模式 / 降级链）见
> [docs/architecture.md](docs/architecture.md)。

```
DSM 桌面磁贴（src/ui/config 注册 MeowPerth.IPMIFanControl.AppInstance）
   └─ 应用窗口（src/ui/dsm-wrapper.js）→ iframe → /webman/3rdparty/ipmifancontrol/index.html
          │                                          （DSM 托管，与 DSM 同源）
          └─ fetch api.cgi?action=…
                 └─ CGI（DSM nginx 执行，套件用户身份；鉴权后代理）
                        └─ unix socket（var/http/ipmfan.sock，0770）
                               └─ ipmfan-daemon.py（常驻）
                                      ├─ sysfs 读：/sys/class/hwmon（nct6792 风扇/温度、
                                      │            coretemp 每核、eth1 网卡）——微秒级
                                      ├─ ipmitool raw 0x30 …（udev 放行后直读；否则 spm-exec 提权）
                                      └─ 曲线引擎：温度源 → 插值 → duty（≥3% 才写）
```

- 窗口注册：`src/ui/dsm-wrapper.js` 定义 `SYNO.SDS.AppInstance` / `SYNO.SDS.AppWindow`，
  `INFO.dsmappname` 指向 AppInstance 类名，`src/ui/config` 以 `"dsm-wrapper.js"` 为节键声明
- 认证：`api.cgi` 先校验 token（请求头 `X-IPMIFan-Token` 或 Cookie `ipmifan_token`），
  再执行官方 `authenticate.cgi` 校验 DSM 会话；两者都不通过返回 `{"error":"unauthorized"}`
- daemon 生命周期：`start-stop-status` 真启停（PID 文件、TERM→20s→KILL）；
  `synopkg` 升级/重启套件都会带动 daemon
- 传感器映射（本板实测，zone 驱动法验证）：

  | IPMI（BMC） | sysfs（nct6792） | 控制 |
  |---|---|---|
  | CPU_FAN1 | fan3 | zone0 |
  | CPU_FAN2 | fan4 | zone0 |
  | SYS_FAN3 | fan1 | zone1 |
  | SYS_FAN1/2（空） | fan2/fan5（空） | — |

  温度对应关系（同刻读数比对）：BMC "System Temp"=SYSTIN、"Peripheral Temp"=CPUTIN、
  "PCH Temp"=PCH_CHIP_CPU_MAX_TEMP、"CPU Temp"≈PECI/coretemp；VRM 三温度为 BMC 独有。

  sysfs 传感器释义（1.0.0-0015 起，UI 显示名 + 过滤规则）：

  | 传感器 | 显示名 | 处理 |
  |---|---|---|
  | Package id 0 / Core N | CPU 封装温度 / 核心 N | die DTS，跟负载 |
  | PECI Agent 0 | — | 隐藏（与封装温度重复） |
  | SYSTIN | 系统/进风温度 | 板面热敏（≈BMC RT1） |
  | CPUTIN | 插座区热敏（备用） | 实测不跟 CPU，非 die |
  | AUXTIN0-3 | — | 隐藏（辅助点，意义不明） |
  | PCH_CHIP_CPU_MAX_TEMP | PCH 芯片温度 | ↔ BMC "PCH Temp" |
  | MAC Temperature | 网卡温度 | 单独阈值 75/90（本就比板载热） |
  | VRMCpu/VRMAB/VRMCD | VRM·CPU供电 / ·AB组 / ·CD组 | BMC SDR 独有，daemon 加读；可作曲线温度源 |
  | （派生） | SATA 最高温度 / SATA 平均温度 | 硬盘表内 SATA 盘汇总，排表首；可作曲线温度源 |

  表内顺序：CPU 封装 → 各核 → **网卡** → 其余板载；风扇 CPU 优先、SYS 在后。
  **3008 HBA 温度当前读不到**：机器无 storcli/megacli/sas3ircu，lsiutil 菜单无温度项，
  mpt3sas 无 hwmon、BMC SDR 也不含它；如需要可像 ipmitool 一样内置 storcli64 再加一行。

## API（`src/ui/api.cgi`）

恒返回 HTTP 200 + JSON，成败由 body 的 `error` 字段表达。daemon 在时全部经它代理；
不在时 CGI 自动降级为直读 ipmitool。

| Action | 方法 | 说明 |
|---|---|---|
| `status` | GET | 激活模式、BMC 模式回读、两 Zone duty、zones（温度源/当前温度/目标 duty/曲线/转速）、风扇与温度列表、温度源清单、BMC 信息、运行环境 |
| `set_mode` | POST | body `{"mode":"standard\|full_speed\|optimal\|heavy_io\|curve"}`；curve 只写配置不动 BMC 字节 |
| `set_duty` | POST | body `{"zone":0\|1,"percent":0-100}`，写 BMC 并返回最新状态 |
| `bmc_reset` | POST | body `{"type":"warm\|cold"}`，复位 BMC（`ipmitool mc reset`）；复位期间由页面轮询恢复 |
| `config` | GET | 读取配置（含 zones 曲线与温度源） |
| `config_put` | POST | 保存配置（字段白名单 + 范围收敛 + 曲线单调性校验） |

POST 同时支持 JSON body 与表单 `payload=<json>`（页面用后者，避免 CGI 的 content-type 兼容问题）。

### 使用的 IPMI 命令（超微私有）

```
ipmitool raw 0x30 0x45 0x00                    # 读取风扇模式
ipmitool raw 0x30 0x45 0x01 <mode>             # 设置风扇模式
ipmitool raw 0x30 0x70 0x66 0x00 <zone>        # 读取区域占空比
ipmitool raw 0x30 0x70 0x66 0x01 <zone> <pct>  # 设置区域占空比
ipmitool mc reset warm|cold                    # BMC 热/冷复位
ipmitool mc info                               # BMC 厂商/固件（缓存 60s）
```

## 配置与数据位置

```
/var/packages/ipmifancontrol/var/   →   /volume1/@appdata/ipmifancontrol/
├── config.json          配置（卸载后保留）
├── token                实例 token（安装期生成，注入页面作认证兜底）
├── ipmfan-daemon.log    daemon 日志（256 KiB 轮转）
├── ipmfan-daemon.pid    daemon PID
└── api.log              CGI 请求日志（256 KiB 轮转）
```

`config.json` 结构（首装默认值见 `spk/var-default-config.json`）：

```json
{
  "poll_interval": 1,            // daemon 轮询间隔（秒）；sysfs 微秒级，1s 无压力
  "active_mode": "full_speed",   // standard|full_speed|optimal|heavy_io|curve
  "refresh_seconds": 1,          // 页面自动刷新（秒）；读 daemon 内存缓存
  "auto_refresh": true,
  "temp_warn_c": 50,             // 告警阈值
  "temp_crit_c": 70,             // 危险阈值
  "zones": {
    "zone0": {"temp_source": "pkg",
              "curve": [[30,30],[40,40],[50,55],[60,65],[70,85],[80,100]]},
    "zone1": {"temp_source": "systin",
              "curve": [[35,30],[45,45],[55,60],[65,80],[75,100]]}
  }
}
```

**卸载不会删除配置**：卸载仅移除程序文件（`@appstore`、`/var/packages` 链接、`3rdparty` 软链），
数据目录保留，重装后自动复用。需彻底清除时手动删除该目录即可。

## 从源码构建

```bash
./build.sh
# → dist/ipmifancontrol_x86_64-dsm7_1.0.0-0009.spk
```

只需 bash、tar、gzip、md5sum、python3，无需 Synology SDK 或 spksrc。
`build.sh` 会自检 Python 语法、JSON 文件、token 占位符与图标是否齐全，
并把 `package.tgz` 的 md5 写进 `INFO` 的 `checksum`。

图标沿用作者原始素材（`PACKAGE_ICON.PNG`、`src/ui/images/icon_{72,256}.png`），
其余尺寸只是把 256 原图等比缩小，**不改变设计**：

```bash
python3 tools/resize_icons.py src/ui/images   # → icon_{16,24,32,48,64}.png
```

## 测试

不依赖 NAS / IPMI 硬件：

```bash
python3 -m unittest discover -s tests -v
# tests/test_api.py    —— CGI 行为（鉴权、body-only action 回归、参数校验）
# tests/test_daemon.py —— 曲线插值 / 曲线校验 / 温度源 id 生成
```

## 本地调试（无需 NAS / 无需 IPMI 硬件）

```bash
python3 tools/dev_server.py                   # http://127.0.0.1:8799（模拟数据）
python3 src/bin/ipmfan-daemon.py              # 单独跑 daemon（sysfs 真实、IPMI 视本机而定）
```

dev_server 默认返回**内置模拟数据**（一台超微主板的典型读数），改 UI 立刻能看到效果；
加 `--real` 则真正执行 `src/ui/api.cgi`。

## 目录结构

```
├── build.sh                     # 一键打包 → dist/*.spk
├── src/
│   ├── bin/
│   │   ├── ipmitool             # 内置 ipmitool（x86-64）
│   │   └── ipmfan-daemon.py     # 守护进程：sysfs 读 + IPMI 写 + 曲线引擎 + unix socket
│   └── ui/
│       ├── index.html           # 应用窗口单页（明暗主题 / 中英文 / 分页 / 曲线编辑器）
│       ├── api.cgi              # CGI：鉴权 + daemon 代理 + 降级直读
│       ├── dsm-wrapper.js       # DSM 原生窗口注册（Ext JS）
│       ├── config               # 磁贴 / 窗口声明
│       └── images/              # 作者原始图标（icon_72/256）+ 缩放尺寸
├── spk/
│   ├── scripts/                 # installer + 六个生命周期薄壳 + start-stop-status
│   ├── conf/privilege           # run-as package / sc-ipmifancontrol
│   └── var-default-config.json  # 首装默认配置
├── tools/
│   ├── resize_icons.py          # 由原图缩放出其余尺寸（不改设计）
│   └── dev_server.py            # 本地开发服务器（模拟 / 真实两种模式）
├── tests/                       # CGI + daemon 单元测试
└── docs/screenshots/
```

## 说明与已知限制

- **包名变更（1.0.0-0002 起）**：套件 ID 由 `IPMIFanControl` 改为小写 `ipmifancontrol`，
  与 IP-Monitor-DSM 命名风格一致。DSM 会视为新套件，从 `1.0-0001` 升级需先卸载再安装
  （配置目录保留，重装后复用）。
- **仅 x86 平台**：内置的 `ipmitool` 为 x86-64 ELF，`INFO` 中只声明 x86 平台 arch。
- **需要 IPMI 内核支持**：必须存在 `/dev/ipmi0`；缺失时 daemon 照常运行（sysfs 部分有效），
  状态显示 `ipmi_error`，界面提示授权/设备问题。
- **仅超微私有命令**：模式/占空比走 `raw 0x30 0x45` / `0x30 0x70 0x66`，
  其他厂商主板通常不可用；此时曲线引擎写 duty 会失败并记入 daemon 日志。
- **风扇名映射为本板实测**：`FAN_NAME_MAP`（fan1=SYS_FAN3 等）来自 SA6400 的 zone 驱动测试，
  换主板可能需调整；未映射的接口显示为 FANn。
- **Nuvoton PWM 通道无效**：本板风扇由 BMC 驱动，写 `pwm1–5`（sysfs）保持得住但风扇不跟随，
  故调速只走 IPMI raw。
- **root 权限依赖**：`ipmitool` 与硬盘扫描（`nvme` / `smartctl`）需经
  SimplePermissionManager 的 `spm-exec` 提权（降级路），未授权时状态页会提示。
  1.0.0-0020 起 postinst 装 udev 规则（`99-ipmifancontrol.rules`）放行直读，
  daemon 日志首行会写明走哪条路（`ipmi access: direct /dev/ipmi0 (udev)`）。
- **smartctl 版本**：DSM 7 自带的 smartctl 6.5 读 NVMe SMART log 会失败（0x4002），
  故 NVMe 盘用 `nvme smart-log`；SATA 盘两者皆可（取属性 194）。
- 未申请 Synology 官方签名，手动安装时的"不受信任"提示属正常。

## 许可

见 [LICENSE](LICENSE)。内置 `ipmitool` 采用 BSD-3-Clause 许可。
