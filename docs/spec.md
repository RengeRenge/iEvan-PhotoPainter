# iEvan PhotoPainter 软件规格说明书（Spec）

| 项目 | 内容 |
|---|---|
| 项目名 | iEvan PhotoPainter |
| 版本 | v1.6（需求基线） |
| 日期 | 2026-12-17 |
| 状态 | 开发中（M1 已完成） |
| 硬件 | Waveshare RPi Zero PhotoPainter（SKU 33137，PhotoPainter B）+ Raspberry Pi Zero 2 W |
| 访问地址 | `http://ievan.local:8080`（主机名 `ievan`，详见 §3.4） |

---

## 1. 项目概述与目标

送给女朋友的「在一起 100 天」纪念日礼物：一台 7.3 英寸六色水墨屏电子相框，用于长期展示她的照片。

核心目标：

1. **方便导入**：她只需要把照片放进 OneDrive 的共享相册文件夹（iPhone 使用 OneDrive App），相框自动从互联网同步到本地。
2. **自动轮播**：每 4 小时随机展示一张照片；夜间静音不刷新。
3. **可控可查**：相框本机提供 Web 后台，用于管理照片（启用/停用、单张旋转与裁剪/缩放）、查看设备状态和日志，并可手动触发刷新等操作。
4. **送礼友好**：默认「填充」裁剪（类似 Windows 桌面壁纸填充），后台可对单张照片单独调整旋转、缩放与裁剪位置，并预览六色水墨屏效果。
5. **非破坏性编辑**：只要照片还在 OneDrive，本地始终保留原图归档；旋转/裁剪/缩放等调整只存参数、不改原图；照片以 OneDrive 为准，OneDrive 删除后下一次成功同步自动清理本地。

---

## 2. 范围

### 2.1 本期范围（In Scope）

- 相框设备端完整软件：OneDrive 同步、选图、六色转码、刷屏、定时任务、日志、状态采集。
- 本机 Web 后台：登录、照片库、单张旋转/裁剪/缩放与六色预览、设备状态、操作按钮、日志、设置。
- 原图本地归档备份与非破坏性编辑保证（见 §5.11）。
- 开发期 PC 模拟运行模式（无硬件即可跑通全流程）。
- systemd 服务与 timer 部署。

### 2.2 非目标（Out of Scope）

- 手机 App、账号体系、多用户/家庭共享。
- 独立服务器端后台（主链路不依赖用户服务器，见 §4.3）。
- 手机网页上传通道（保留为后续可选扩展，见 §13）。
- 在线文字生成图片（AI 模型）等与轮播无关的功能。
- 电池续航优化策略（设备默认常插电，见 §3.6）。

---

## 3. 硬件与系统约束

### 3.1 设备参数

| 项 | 值 |
|---|---|
| 屏幕 | 7.3inch e-Paper (E)，E Ink Spectra 6（E6）六色 |
| 分辨率 | 800 × 480（横向） |
| 颜色 | 黑、白、红、黄、蓝、绿（6 色），2 级灰度 |
| 全屏刷新 | 约 12 秒，过程中闪烁属正常 |
| 主控 | Raspberry Pi Zero 2 W（4 核，512MB RAM） |
| 无线 | **仅 2.4GHz Wi-Fi**，不支持 5GHz |
| RTC | DS3231（I²C，地址 `0x68`） |
| UPS/电量计 | INA219（I²C，**实测地址 `0x43`**，非通用 `0x40`；config 寄存器 `0x399F`，母线电压读数即电池电压），3.7V 锂电池（PH2.0） |
| 供电 | USB Type-C 输入 5V；电池开关仅控制整机供电，不影响充电 |
| 存储 | TF 卡（64GB），Zero 2W 无板载存储 |

> 水墨屏断电后仍保持最后显示的画面，因此「屏幕上有图」不能作为刚开机或刷新成功的证据；必须观察到刷新过程（约 12 秒闪烁）或图片发生变化。

### 3.2 GPIO 引脚对应（板内已连通，用于核对与排查）

| 墨水屏信号 | BCM 编号 | 40Pin 物理脚 |
|---|---|---|
| VCC | 3.3V | 3.3V（pin 1 / 17） |
| GND | GND | GND（pin 6 / 9 / 14 等） |
| DIN | GPIO10 (MOSI) | 19 |
| CLK | GPIO11 (SCLK) | 23 |
| CS | GPIO8 (CE0) | 24 |
| DC | GPIO25 | 22 |
| RST | GPIO17 | 11 |
| BUSY | GPIO24 | 18 |
| **PWR** | **GPIO27** | **13** |

- ⚠️ **PWR = GPIO27**，与微雪通用墨水屏例程不同；直接复用通用 demo 时必须修改代码。
- 3Pin 串口调试口：TX = GPIO14（物理脚 8）、RX = GPIO15（物理脚 10）、GND（物理脚 6）。接 CH343 USB-UART 小板时：`板 TX → 小板 RXD`、`板 RX → 小板 TXD`、`GND ↔ GND`，不接 VCC，小板跳帽拨 3.3V。
- I²C：SDA = GPIO2（pin 3）、SCL = GPIO3（pin 5），板内连接 DS3231 与 INA219。

### 3.3 操作系统与系统配置

- **Raspberry Pi OS Lite (64-bit)**，烧录至 TF 卡。2026-12-16 起官方镜像已基于 **Debian 13 (trixie)**（`/etc/os-release` 为 `PRETTY_NAME="Debian GNU/Linux 13 (trixie)"`，Python 3.13），与 Bookworm 的主要差异：
  - 系统 Python 为外部管理环境（PEP 668），`pip` 默认未安装 → 应用依赖装在 `/opt/photoframe/venv`（`python3 -m venv --system-site-packages`），复用 apt 的 `python3-pil`/`python3-numpy`；
  - `apt` 默认源在国内很慢，部署时切换为清华镜像 `mirrors.tuna.tsinghua.edu.cn`。
- **`i2c-dev` 必须单独加载**：`dtparam=i2c_arm=on` 只创建总线，不生成 `/dev/i2c-1` 设备节点；需 `echo i2c-dev > /etc/modules-load.d/ievan-i2c.conf` 后重启，`i2cdetect -y 1` 才能用。
- boot 分区 `config.txt` 需包含：

  ```
  enable_uart=1
  dtparam=spi=on
  dtparam=i2c_arm=on
  ```

- `cmdline.txt` 同一行末尾追加：`console=serial0,115200`。
- 串口控制台用于兜底排障；设备名 `/dev/ttyS0`（mini UART），不是 `/dev/ttyAMA0`。
- 通过 Raspberry Pi Imager 预配置 Wi-Fi（2.4GHz，国家 CN）、SSH、用户名密码、时区 `Asia/Shanghai`。
- Python 3 运行环境；依赖：`Flask`、`Pillow`、`pillow-heif`、`numpy`、`spidev`、`gpiozero`/`lgpio`、`smbus2`（或等价 I²C 库）、`rclone`、`avahi-daemon`（mDNS）。
- 屏幕驱动复用微雪官方例程 `RPi_Zero_PhotoPainter/7in3_e-Paper_E`（型号 `epd7in3e`）的 Python 实现，随项目 vendor 至 `photoframe/epd/`（**不改动官方文件**）。官方例程 `PWR_PIN = 18`，本板为 **GPIO27**，由 `photoframe.display.EpdDisplay` 在运行时纠正引脚（关闭旧 LED、把 `PWR_PIN` 与 `GPIO_PWR_PIN` 指到 27），实测刷屏正常。

#### 3.3.1 网络配置（多网络、优先级、兜底热点）

- 网络由 NetworkManager 管理（Bookworm 默认），可保存多个 Wi-Fi；开机或断线后自动在「已保存且当前可用」的网络中择一连入，行为与手机一致。
- 首个网络由 Imager 预配置写入；其余网络在设备上追加即可，不需要重烧系统：

  ```bash
  sudo nmcli device wifi connect "<SSID>" password "<密码>"   # 新增并立即连接
  nmcli -f NAME,TYPE,AUTOCONNECT connection show              # 已保存的网络列表
  nmcli -f NAME,DEVICE connection show --active               # 当前在用哪个
  sudo nmcli connection delete "<SSID>"                       # 删除某个网络
  ```

- 多个网络同时可用时按优先级选择（值大者优先）：`connection.autoconnect-priority`，建议家庭 Wi-Fi 设 10、手机热点设 0。
- 隐藏 SSID 需显式允许主动扫描：`sudo nmcli connection modify "<SSID>" wifi.hidden yes`。
- 硬件限制：Zero 2 W 仅支持 2.4GHz，5GHz 的配置可以保存但永远无法连上；国家码 CN 由 Imager「本地化」一次性写入，不随单个连接设置。
- mDNS 兜底：酒店/公司/商场等网络的客户端隔离（AP isolation）或 mDNS 屏蔽会导致 `ievan.local` 解析失败，此时改用本节串口控制台排障，或按当时分配到 IP 直连 `http://<IP>:8080`。
- 兜底热点（默认不启用）：可配置为「连续 N 分钟无任何已知网络可连」时自动开启 `ievan-setup` 热点，供手机接入后台现场换网。属运维便利项，M1 不实现，记入 §13。

### 3.4 主机名与访问地址（已定）

- 系统主机名：`ievan`（Linux/NetBIOS 主机名规范要求为小写字母、数字、连字符）。
- Web 后台地址：**`http://ievan.local:8080`**（iOS/macOS/Windows 10+ 通过 mDNS/Bonjour 直接解析）。
- 用户手输 `http://iEvan:8080` 也可以：DNS 与浏览器对主机名大小写不敏感，实际等价于 `ievan`。但普通家用路由器默认不会把主机名 `ievan` 注册为 DNS，所以**建议统一使用 `http://ievan.local:8080`**。
- 若希望不带 `.local` 也能访问：在路由器设置静态 DHCP/DNS 映射 `ievan → 相框局域网 IP`，或在访问端 hosts 文件加一行（或使用 Tailscale MagicDNS）。
- Web 服务监听 `0.0.0.0:8080`（局域网可访问），需登录（见 §5.7）。

### 3.5 配件与物料清单

| 物料 | 用途 | 状态 |
|---|---|---|
| TF 卡读卡器（或带 microSD 槽的电脑） | 首次烧录系统（一次性） | ⚠️ 待准备 |
| 5V/2.5A 以上 Type-C 电源头 + 线 | 相框常供电 | 待确认 |
| 7.3" 相框本体（含 Zero 2W、64GB TF 卡） | 主机 | 已购（预装，TF 卡出厂无系统） |
| 3Pin 串口线 + CH343 USB-UART 小板 | 串口调试 | 套装自带，已验证回环正常 |
| 锂电池（PH2.0 3.7V）+ RTC 电池（SH1.0 3V） | 可选；常插电场景非必需 | 待确认套装是否含 |
| 相框所在地的 2.4GHz Wi-Fi | 同步 OneDrive | ⚠️ 待提供 SSID/密码 |

### 3.6 供电与刷新节奏（已定）

- **常插电**：Type-C 5V 常供电，不需要低电量关机策略。
- 每 4 小时整点触发：`00:00 / 04:00 / 08:00 / 12:00 / 16:00 / 20:00`。
- **夜间静音时段**：默认 `23:00–07:00`，落在静音时段内的触发点（00:00、04:00）**跳过、不补刷**；因此每天实际刷新 4 次（08/12/16/20 点）。
- 手动操作（立即刷新、换下一张等）不受静音时段限制。
- 时间基准：NTP 联网校时，DS3231 RTC 在断网时兜底。

---

## 4. 总体架构

### 4.1 数据流

```
她的 iPhone（OneDrive App → 共享相册文件夹）
                │  OneDrive 云端同步
                ▼
        OneDrive 相册文件夹
                │  相框内 rclone sync（出站 HTTPS，镜像 OneDrive，每次刷新前执行）
                ▼
┌──────────────────── Raspberry Pi Zero 2 W（相框内）────────────────────┐
│  /opt/photoframe/photos    OneDrive 拉取区（原图，应用只读）              │
│  /opt/photoframe/archive   原图归档（按 sha256 内容寻址，随源删除清理）    │
│  /opt/photoframe/cache     转码缓存（800×480 六色 BMP，可重建）           │
│  /opt/photoframe/data      photoframe.db（SQLite）                      │
│  /opt/photoframe/logs      运行日志                                     │
│                                                                         │
│  Web 后台（Flask :8080）        定时刷新任务（systemd timer / 手动触发）   │
│   ├ 照片库 / 单张旋转裁剪 / 预览  ├ 静音时段判断                          │
│   ├ 设备状态 / 操作按钮           ├ rclone sync                         │
│   └ 日志 / 设置                  ├ 选图（洗牌轮播）                       │
│                                  ├ 转码（六色 + 旋转 + 裁剪）             │
│                                  ├ 刷屏（epd7in3e，PWR=GPIO27）           │
│                                  └ 记录状态与日志                         │
└─────────────────────────────────────────────────────────────────────────┘
```

### 4.2 设备内组件

| 组件 | 职责 |
|---|---|
| `photoframe.web` | Flask Web 后台 + 静态页面，常驻服务 |
| `photoframe.cli` | 任务入口：`refresh`（完整流程）、`sync`、`next`、`convert`、`simulate`、`auth` |
| `photoframe.sync` | 封装 rclone：`sync` 镜像 OneDrive → 本地，解析结果，超时与错误处理；OneDrive 授权维护（错误识别、配置备份、写入新 token）；仅同步成功时触发本地删除清理 |
| `photoframe.library` | 扫描本地照片、HEIC 解码、入库、哈希去重、原图归档（`archive/`）；源删除后清理归档/缓存/记录 |
| `photoframe.render` | 旋转 + 裁剪/缩放 + 六色抖动转码 + 缓存；六色模拟预览（只读原图归档，绝不写回） |
| `photoframe.selector` | 洗牌轮播选图、历史记录、空库兜底 |
| `photoframe.display` | 刷屏驱动封装（真实 EPD / PC 模拟屏） |
| `photoframe.device` | INA219 电量、RTC 时间等设备状态读取 |
| `photoframe.storage` | SQLite 访问、设置项、状态键值 |

### 4.3 与用户服务器的关系

- 主链路**不依赖**用户服务器；相框直接连 OneDrive 与本地后台。
- 用户服务器可留作后续扩展（如二级备份、额外图片源），本期不接入。
- 外网访问后台/SSH 的推荐方式：相框与手机/电脑都安装 **Tailscale**（免费），通过内网 IP 或 MagicDNS 访问 `http://ievan:8080`；无需公网 IP、端口映射或修改服务器。

### 4.4 运行环境与目录

```
/opt/photoframe/
├── photoframe/              # 项目代码包（含 vendored 官方 epd 驱动 photoframe/epd/ 与模板 photoframe/templates/）
├── venv/                    # Python 虚拟环境（--system-site-packages，复用 apt 的 Pillow/numpy）
├── photos/                  # rclone sync 镜像（原图，应用只读）
├── archive/                 # 原图归档：<sha256前2位>/<sha256>.<ext>（与 OneDrive 照片对应，只读）
├── cache/                   # 转码缓存 BMP（可随时清空重建）
├── data/photoframe.db       # SQLite
├── data/default.bmp         # 空库兜底默认图（可由后台上传更换）
├── data/backups/photoframe-YYYYMMDD.db # 数据库每日轻量备份（保留最近 7 份）
├── data/thumbs/             # 照片库缩略图缓存（可删，自动重建）
├── logs/photoframe.log      # 运行日志（5MB × 30 轮转）
└── config/config.yaml       # 配置（rclone_bin、rclone_source、display_mode、sync_timeout、oauth_client_id/oauth_client_secret/oauth_tenant、ina219_address；含 secret 时权限 600）
~/.config/rclone/rclone.conf # 相框专用的 OneDrive 授权 token（权限 600，运行用户可写）
~/.config/rclone/rclone.conf.bak # 重新授权/写入前的上一份配置备份（权限 600）
```

- **授权独立性**：相框使用自己单独的 OneDrive 授权 token，**不与开发 PC 或其他设备共用同一份 `rclone.conf`**（微软会轮换 refresh token，多端共用会互相失效）。
- 运行相框任务与 Web 后台的用户必须是同一个（对 `rclone.conf` 有读写权限），并显式传入同一个 `--config` 路径，确保 rclone 刷新后的新 token 能写回。
- 建议在 Azure 免费注册自有应用并使用自定义 `client_id`（rclone `Making your own client_id`），避免与所有用户共用 rclone 默认 client_id 带来的限流/策略变化风险。

---

## 5. 功能需求

### 5.1 FR-1 OneDrive 同步

- 使用 `rclone sync <remote:相册目录> /opt/photoframe/photos`（镜像同步，OneDrive 是唯一事实源），每次定时任务开始前执行一次；后台可关闭自动同步或手动触发。
- 同步参数需排除隐藏文件与临时文件：`--exclude ".*"`、`--exclude "._*"`、`--exclude "*.tmp"`、`--exclude "*.part"`（避免 macOS/同步中的临时文件引发问题）。
- **只同步支持的图片格式**：`--include "*.jpg"` / `*.jpeg` / `*.png` / `*.heic` / `*.heif`（含大写扩展名），其后 `--exclude "*"`；`--max-size 50M` 与 FR-2 单文件上限一致。原因：相机胶卷类目录常混有视频（单个可达数百 MB），全量镜像会撑爆 TF 卡（2026-12-18 实测 9 个 MP4 即占 7GB）。rclone 过滤规则按出现顺序匹配，`--include` 必须写在 `--exclude "*"` 之前。
- 单次同步超时默认 300 秒；失败不阻塞后续选图与刷屏。
- 记录并展示：上次同步时间、成功/失败、耗时、失败原因（后台红字提示）。
- 同步完成后比对本地照片：
  - **新增文件**：经哈希去重后入库并生成缩略图；
  - **OneDrive 端删除或改名**：rclone sync 会把 `photos/` 中对应文件删除；随后自动清理该照片的归档（若没有其他照片引用同一 `content_hash`）、对应转码缓存、数据库记录及选图队列中的 id。若被删的是当前显示照片，屏幕上会保留到下一次刷新（水墨屏物理特性），下一次刷新自动换成其他照片；
  - 清理**仅在一次同步成功完成（rclone 退出码 0）后执行**；同步失败、超时或中断时不执行任何本地删除，避免网络异常误删。
- 同名文件内容发生变化时：新内容作为当前版本入库与归档，旧版本归档与缓存（不再被任何照片引用）一并清理。
- 入库时把原图原样复制到 `archive/`（内容寻址，只读）；后续所有转码只读归档原图。
- 不把 OneDrive 凭证暴露给 Web 前端；`rclone.conf` 权限 600。

**OneDrive 授权维护（FR-1a）**：

- rclone 每次调用都会自动用 refresh token 续期并把新 token 写回 `rclone.conf`；因此：
  - `rclone.conf` 必须对运行用户可写、权限 600，且所有任务（定时刷新、后台手动同步、重新授权）使用同一用户和同一 `--config` 路径；
  - **每次同步前先备份当前 `rclone.conf`** 为 `rclone.conf.bak`（覆盖式保留最近一份，权限 600），防止并发/异常写坏配置；所有 rclone 调用与刷新任务共用同一把文件锁串行执行，禁止并发写配置；
  - 不与其他设备共用同一份 token（多端共用会因 refresh token 轮换导致 `invalid_grant`）。
- **认证失败识别**：rclone 退出非 0 且 stderr 命中认证类错误（`invalid_grant`、`token expired`、`Unauthenticated`、`invalid_client`、`unauthorized`、`401` 等）时，标记 `sync_auth_failed=1` 并记录脱敏后的错误摘要；仍按同步失败处理：**不执行任何本地删除**，继续使用本地照片轮播。
- **重新授权（无需 SSH/串口）**：
  - **设备码一键授权（推荐，v1.4）**：后台「OneDrive 授权」页点击「生成授权验证码」，调用微软 OAuth 2.0 Device Code Flow（`login.microsoftonline.com/{tenant}/oauth2/v2.0/devicecode`），页面显示 8 位验证码与微软授权链接（自动轮询 `token` 端点）；用户在手机/电脑浏览器登录微软账号并同意后，后台自动换取 token、调用 Graph `/me/drive` 获取默认 `drive_id`、写入 `rclone.conf` 并自动验证同步。无需 PC 安装 rclone、无需粘贴 JSON。
    - 使用自建 Azure 应用：`config/config.yaml` 配置 `oauth_client_id`、可选 `oauth_client_secret`、`oauth_tenant`（默认 `common`）；**推荐使用公共客户端（不创建/不填写 `oauth_client_secret`，v1.5）**，不存在客户端密码过期问题，长期无需手动轮换；若填写 secret（最长 2 年）则按机密客户端使用；写入配置时同步更新 `rclone.conf` 的 `client_id`（有 secret 时写入，无 secret 时移除该字段）及 `drive_id`/`drive_type`，保证 rclone 后续可自动刷新 token；`rclone.conf` 不存在时会自动创建 `[onedrive]` 段；详细注册与配置步骤见 §8.4；
    - 需在 Azure 应用注册中配置「允许公共客户端流 = 是」与委托权限：`Files.Read`、`Files.ReadWrite`、`Files.Read.All`、`Files.ReadWrite.All`、`offline_access`、`User.Read`、`Sites.Read.All`；公共客户端无需创建客户端密码；
    - 授权配置缺失时，页面直接展示上述配置步骤；设备码/授权响应中的 token 不写入页面、日志与审计记录。
  - 在任意一台电脑上执行 `rclone authorize "onedrive"`，把输出的 token JSON 粘贴到 Web 后台「OneDrive 授权」页（或上传完整的 `rclone.conf`）；
  - 服务端校验输入格式（token JSON 必须为对象且包含 `access_token`、`refresh_token`、`expiry`），合并进现有 remote 段（不破坏 `client_id` / `drive_id` 等其他字段）或校验后整份替换；
  - 写入前自动备份旧配置，原子写入并设权限 600；**token 内容不回显到页面、不写入日志**；
  - 保存后自动执行一次同步验证：成功则清除 `sync_auth_failed` 并更新同步状态，失败则保留错误信息供排查；
  - CLI 等价入口：`photoframe auth --token-file <json>`（或 `--token-json`、`--config-file`），见 §8.1。
- 系统时间需正确（NTP 优先、RTC 兜底），避免 token 时间校验失败。
- （可选，M4）连续同步失败或授权失效时通过飞书/邮件提醒管理员。

### 5.2 FR-2 图片格式与预处理

- 支持格式：`jpg / jpeg / png / heic / heif`。
- iOS 常见情况处理：
  - HEIC/HEIF 由 `pillow-heif` 解码（服务器/相框本地解码）；
  - EXIF Orientation 必须应用（手机照片方向正确）；
  - Display P3/广色域转 sRGB 后再量化；
  - Live Photo 只取静态照片部分（`.HEIC`），同名 `.MOV` 忽略；
  - 删除照片中的 GPS 等 EXIF 不进入展示环节（不对外展示原图）。
- 不支持或损坏的文件：跳过、记录日志，不参与选图。
- 单文件大小上限 50MB；超限跳过并记日志。

### 5.3 FR-3 六色转码与裁剪规则

- 输出：800×480、24-bit BMP，颜色限定为 E6 官方六色调色板（黑/白/红/黄/蓝/绿），由官方 `epd7in3e` 驱动可直接刷屏。
- 抖动算法：Floyd–Steinberg 误差扩散（与官方六色转换工具效果对齐；调色板 RGB 与驱动颜色编码的映射集中在 `app/render/palette.py`，用官方工具输出样图做回归校验）。
- **处理顺序固定**：解码 + EXIF 方向 → 旋转 → 填充裁剪（缩放/定位） → 六色抖动。
- **旋转**（单张设置，Web 后台可调）：
  - `rotation`：顺时针旋转角度（度），范围 0–359.9，默认 0；
  - 提供 0° / 90° / 180° / 270° 快捷按钮，也支持任意角度输入/滑块；
  - 旋转后统一按「填充」模式裁剪到 800×480，不出现黑边/白边。
- **默认裁剪模式 = 填充（fill）**：等比缩放至刚好覆盖 800×480，居中裁剪超出部分（等价于 Windows 桌面壁纸「填充」）。
- **单张覆盖设置**（Web 后台可调，均为非破坏性参数）：
  - `rotation`：旋转角度，默认 0（见上）；
  - `zoom`：缩放系数，范围 1.0–4.0，默认 1.0（相对默认填充的放大倍数）；
  - `center_x / center_y`：裁剪中心点，范围 0.0–1.0（归一化坐标），默认 0.5 / 0.5；
  - 未自定义时按默认填充处理；提供「恢复默认」按钮（rotation=0、zoom=1.0、center=0.5/0.5）；设置页另提供「全部照片恢复默认」。
- **六色模拟预览**：后台基于同一套调色板 + 抖动算法生成预览图（与最终刷屏结果一致的 BMP 渲染为 PNG 展示），调整旋转/缩放/裁剪位置时可实时预览。
- **缓存**：缓存键 = `hash(content_hash + rotation + zoom + center_x + center_y + 版本号)`；命中则直接使用；参数修改或照片内容变化后自动生成新缓存；缓存可随时清空并从原图归档重建；旧缓存定期清理，默认上限 500 张（约 575MB）并保留当前图。
- 性能目标：Zero 2W 上单张转码 ≤ 30 秒（作为 NFR，实机 M2 验收；若超时则优化或后台异步预转码）。

### 5.4 FR-4 选图策略

- 选图模式默认：**洗牌轮播（Shuffle Bag）**——把所有 `enabled=1` 的照片打乱成当前轮队列，依次抽取；一轮内不重复；新一轮重新洗牌且保证第一张 ≠ 上一张。
- 新照片（同步新增且启用）在入库后随机插入当前轮队列；被停用（enabled=0）的照片在下一次抽取时跳过并从队列移除（照片记录与原图均不删除）。
- 历史与统计：记录每张照片 `shown_count`、`last_shown_at`；记录展示历史 `history`。
- 后台可切换为「纯随机」（每次独立均匀随机，允许重复，仅避免连续相同）作为备选项；默认仍为洗牌轮播。
- 空库兜底：没有可用照片时显示默认图（`data/default.bmp`，可由后台更换，可选做纪念日专属图），并记日志。

### 5.5 FR-5 调度规则

- systemd timer 每 4 小时整点触发一次刷新任务（见 §8.2）。
- 触发后先判断静音时段：处于静音时段直接退出并记一行日志，不补刷。
- 定时任务为 one-shot：同步 → 选图 → 转码 → 刷屏 → 记录状态；任意一步失败按 §10 容错处理。
- 开机/重启：不强制刷新（屏幕物理保留上一张图）；等待下一个非静音触发点。
- 时间：NTP 优先，RTC 兜底；时区 `Asia/Shanghai`。
- next_refresh_at 在后台展示，按静音规则计算下一个有效触发时刻。

### 5.6 FR-6 刷屏

- 通过 `epd7in3e` 驱动刷屏，注意 PWR = GPIO27（非官方通用 demo 默认值）。
- 刷新期间加全局锁（`fcntl.flock`），禁止并发刷新；失败重试一次，仍失败则记录错误并跳过。
- 刷新前先完成 BMP 转码与文件校验（尺寸、颜色合法性），避免把坏图送进驱动。
- 记录耗时（预期 10–20 秒）。

### 5.7 FR-7 Web 后台

监听 `0.0.0.0:8080`，地址 `http://ievan.local:8080`；单管理员账号 + 密码登录（密码哈希存储，会话 Cookie + CSRF 防护；登录失败 5 次锁定 60 秒）。

| 页面/模块 | 需求 |
|---|---|
| 概览/设备状态 | 当前显示照片 thumb、下次刷新时间（已按静音规则计算）、上次同步时间与结果、**OneDrive 授权状态（正常/已失效）与脱敏错误摘要**、电量电压/充电状态（INA219）、系统运行时长、SD 卡剩余空间 |
| 照片库 | 网格缩略图；显示启用/停用、显示次数、上次显示时间、当前显示标记；支持启用/停用、筛选；**不提供删除原图的破坏性操作**（想隐藏照片用「停用」，本地原图与归档始终保留） |
| 单张调整 | 画布拖拽 + 缩放条 + 旋转（0/90/180/270 快捷 + 任意角度）+ 六色模拟预览；保存（更新旋转/裁剪参数并失效缓存）；恢复默认；「仅重刷当前图」；所有调整只写数据库参数，不修改原图 |
| 批量/重置 | 设置页提供「全部照片恢复默认调整」（保留启用状态），同样是非破坏、可逆操作 |
| 操作 | `立即刷新`（完整流程，含同步与选下一张）、`换下一张`（不等同步，直接选下一张）、`立即同步 OneDrive`、`重新转码`（清本图缓存并重建） |
| OneDrive 授权 | 显示授权状态（正常/已失效）、最后成功同步时间与错误摘要；**方式一（推荐）设备码一键授权**：点击生成验证码/授权链接，后台自动轮询完成授权并写入 `rclone.conf`、验证同步（未配置 Azure 应用时展示注册步骤）；方式二：粘贴 `rclone authorize "onedrive"` 输出的 token JSON（合并进现有 remote）；方式三：上传完整 `rclone.conf`；保存前校验格式、自动备份旧配置并设权限 600；保存后自动执行一次同步验证并更新状态；页面与日志均不回显 token |
| 日志 | 按时间倒序展示最近日志（默认 300 行，可调），按级别筛选（INFO/WARN/ERROR），支持下载完整日志；自动刷新按钮 |
| 设置 | 刷新间隔（默认 4 小时，≥1）、静音时段（默认 23:00–07:00）、选图模式（洗牌/纯随机）、自动同步开关、后台账号密码修改、默认图上传/更换、**相册目录（`rclone_source`）配置**、全部照片恢复默认调整、清空全部转码缓存 |
| 相册目录选择（v1.7） | 设置页「浏览 OneDrive 并选择目录」：调用 `rclone lsjson --dirs-only --max-depth 1` 逐级浏览 OneDrive 目录（面包屑 + 子目录列表 + 上/下一级），点击即把 `remote:path` 写回 `config/config.yaml` 的 `rclone_source`（保留其他键与注释，原子写入 600）；也可手动填写。路径校验拒绝 `..`、反斜杠与控制字符。授权失效或 rclone 缺失时页面给出明确错误提示 |

- 所有操作均记录操作日志（谁/何时/做了什么）。
- 前端资源本地自带，不依赖公网 CDN（相框可能处于无外网环境）。

### 5.8 FR-8 日志

- 日志文件：`/opt/photoframe/logs/photoframe.log`，按大小/日期轮转（建议单文件 5MB，保留 30 天）。
- 格式：`时间 | 级别 | 模块 | 消息`；同步/选图/转码/刷屏/后台操作/错误分别打点。
- Web 端可查看与下载；不记录密码、token 等敏感信息。

### 5.9 FR-9 容错约定

| 场景 | 行为 |
|---|---|
| 断网 / OneDrive 同步失败 | 用本地已有照片继续轮播；日志记录并后台醒目提示最后成功同步时间；后台照片库仍可用；**不执行任何本地删除** |
| OneDrive 授权失效 | 识别为认证失败并置 `sync_auth_failed=1`；不删除本地照片/归档/缓存，继续本地轮播；后台红字提示「OneDrive 授权已失效」并提供「重新授权」入口；重新授权并同步成功后自动清除提示 |
| OneDrive 端删除照片 | 下一次同步成功（rclone 退出码 0）后，自动删除本地原图、归档、缓存与数据库记录，并从选图队列移除；同步失败则暂不删除，待下次成功同步再清理 |
| 照片目录为空 / 全部停用 | 显示默认图并记日志；不崩溃 |
| 单张转码失败 | 自动跳到下一张候选并记录错误 |
| 刷屏失败 | 重试 1 次；仍失败记录错误；下一次定时任务继续 |
| 刷新中遇到并发请求 | 文件锁排队/直接返回「正在刷新」 |
| 断电重启 | 屏幕保持旧图；时间由 RTC/NTP 恢复；队列状态从 SQLite 恢复 |
| Web 后台读取电量失败 | 显示 N/A 并记日志，不影响其他功能 |

### 5.10 FR-10 安全

- Web 后台必须登录；密码使用 bcrypt/scrypt 哈希；会话 Cookie `HttpOnly`、`SameSite=Lax`。
- 默认仅局域网/Tailscale 可达，不直接暴露公网；若做端口映射必须上 HTTPS 反向代理。
- `rclone.conf`、配置中的凭证文件权限 600，仅运行用户可读。
- 文件名校验：防止路径穿越；仅处理允许的图片扩展名。

### 5.11 FR-11 非破坏性编辑与原图归档

**原则：编辑永远不破坏原图；删除只跟随 OneDrive（唯一事实源）。**

- `archive/` 原图归档：每张成功入库的原图按内容哈希（`sha256`）原样保存一份，只读：
  - 旋转、裁剪、缩放、启用/停用、清空缓存、同步失败等操作**永远不会**修改或删除归档中的原图；
  - 只有「OneDrive 端删除/改名且同步成功」才会清理对应归档（按 `content_hash` 引用计数，仍被其他照片引用时保留）；
  - 同一张照片重复下载按哈希去重，不重复占用空间。
- `photos/` 拉取区由 rclone sync 维护（镜像 OneDrive），应用自身只读；后台不直接改动它。
- 旋转、缩放、裁剪位置、启用/停用全部只存 SQLite 参数：
  - 不生成「已修改的原图」，不覆盖任何原文件；
  - 任何调整都能通过「恢复默认」还原到初始渲染；
  - 同一 `rel_path` 内容更新或 OneDrive 改名后，按新照片入库，参数回到默认。
- `cache/` 转码缓存是纯派生物：随时可整体清空，下次按需从 `archive/` 重建；不丢失设置（在数据库）与原始数据。
- 后台不提供删除原图的功能；需要**暂时隐藏**照片用「停用」（可一键重新启用）；需要**真正删除**某张照片时，在 OneDrive 相册文件夹删除它，相框下次同步成功后自动从本地清除（无开关、默认行为）。
- 数据库轻量备份：每次同步/刷新后（或每日）备份 SQLite 到 `data/backups/photoframe-YYYYMMDD.db`，保留最近 7 份，防止误操作丢失裁剪/统计参数。
- 验收：编辑类操作后归档原图内容与哈希保持不变（AC-11）；OneDrive 删除后同步成功会清理本地（AC-12）。

---

## 6. 数据模型（SQLite: `/opt/photoframe/data/photoframe.db`）

```sql
-- 照片表
CREATE TABLE photos (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  rel_path      TEXT NOT NULL UNIQUE,      -- 相对 photos/ 的路径（保留原始文件名）
  content_hash  TEXT NOT NULL,             -- 文件内容哈希（去重/缓存键）
  archive_path  TEXT NOT NULL,             -- 相对 archive/ 的原图归档路径（只读；源删除且同步成功时清理）
  format        TEXT NOT NULL,             -- jpg/png/heic...
  width         INTEGER,
  height        INTEGER,
  enabled       INTEGER NOT NULL DEFAULT 1,
  is_custom_crop INTEGER NOT NULL DEFAULT 0,
  rotation      REAL NOT NULL DEFAULT 0,   -- 顺时针角度 0–359.9
  zoom          REAL NOT NULL DEFAULT 1.0,
  center_x      REAL NOT NULL DEFAULT 0.5,
  center_y      REAL NOT NULL DEFAULT 0.5,
  shown_count   INTEGER NOT NULL DEFAULT 0,
  last_shown_at TEXT,
  added_at      TEXT NOT NULL
);

-- 展示历史
CREATE TABLE history (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  photo_id   INTEGER,
  shown_at   TEXT NOT NULL,
  trigger    TEXT NOT NULL,   -- schedule | manual_refresh | next | redisplay
  result     TEXT NOT NULL,   -- ok | failed | skipped
  message    TEXT
);

-- 键值状态
CREATE TABLE state (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
-- 常用 key：current_photo_id, last_shown_photo_id, bag(json id 数组),
--           last_sync_at, last_sync_result, last_sync_duration,
--           last_sync_error_type(空|auth|timeout|other), last_sync_error(脱敏摘要),
--           sync_auth_failed(0|1), last_refresh_at

-- 设置
CREATE TABLE settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
-- refresh_interval_hours=4, quiet_start="23:00", quiet_end="07:00",
-- selection_mode="shuffle", auto_sync="1", default_image="default.bmp",
-- admin_username, admin_password_hash

-- 操作审计（可选复用 history/独立表）
CREATE TABLE audit_log (
  id         INTEGER PRIMARY KEY AUTOINCREMENT,
  at         TEXT NOT NULL,
  action     TEXT NOT NULL,
  detail     TEXT
);
```

---

## 7. 关键算法伪代码

### 7.1 定时刷新任务（`photoframe.cli refresh`）

```
lock = acquire_flock("/opt/photoframe/data/refresh.lock")
if now in quiet_hours and not args.force:
    log("静音时段，跳过"); exit 0
sync_ok = False
if settings.auto_sync:
    try: sync_onedrive(); sync_ok = True   # rclone sync（镜像 OneDrive），失败仅记录
    except: log_error(); continue_with_local()
scan_library(cleanup_missing=sync_ok)      # 入库新图 + 归档；仅同步成功时清理 OneDrive 已删除的照片
photo = selector.pick_next() or default_image
bmp   = render.get_or_convert(photo) # 失败则重选一次
display.show(bmp)
record_state_and_history(photo, trigger="schedule")
```

### 7.2 洗牌轮播（Shuffle Bag）

```
enabled_ids = 所有 enabled=1 的 photo.id
bag = read_state_json("bag") ∩ enabled_ids
if bag is empty:
    bag = shuffle(enabled_ids)
    if len(bag) > 1 and bag[0] == last_shown_id:
        swap bag[0] 与随机另一个位置
photo_id = bag.pop(0)
last_shown_id = photo_id
save_state(bag, last_shown_id, current_photo_id=photo_id)
```

新照片入库时随机插入当前 bag；停用的照片在下次读取时过滤掉（照片记录与原图不删除）。

### 7.3 转码（简化）

```
img = open_image(archive_path)       # 只读原图归档；pillow-heif 注册；EXIF orientation；转 sRGB
cache_key = hash(content_hash, rotation, zoom, cx, cy, RENDER_VERSION)
if cache[cache_key] exists: return it
img = img.rotate(-rotation, expand=True)   # 顺时针 rotation 度（PIL 逆时针为正，取负）
# 默认填充：cover 缩放到 800×480 后居中裁剪；
# 自定义：先按 cover 缩放，再乘 zoom，再按 (cx, cy) 定位裁剪窗口
cropped = crop_fill(img, zoom, cx, cy, 800, 480)
palette = E6_PALETTE                  # 黑 白 红 黄 蓝 绿
bmp = floyd_steinberg_6color(cropped, palette)   # 输出 800×480 24-bit BMP
save_cache(cache_key, bmp)
return bmp
```

---

## 8. 服务、命令与部署

### 8.1 CLI 命令

| 命令 | 说明 |
|---|---|
| `photoframe refresh [--force]` | 执行完整定时流程；`--force` 忽略静音时段 |
| `photoframe sync` | 仅同步 OneDrive 并入库 |
| `photoframe next` | 选下一张并刷屏（不强制同步） |
| `photoframe convert <rel_path>` | 单张转码到缓存并输出结果路径 |
| `photoframe simulate [--photo X]` | PC 模拟模式：不连屏幕，输出转码 BMP 与预览 PNG |
| `photoframe auth --token-file X` | 将 `rclone authorize "onedrive"` 得到的 token JSON 写入 `rclone.conf`（备份旧配置、权限 600、支持 `--token-json` / `--config-file` / `--rclone-config` / `--remote`） |
| `photoframe web [--port 8080]` | 启动 Web 后台（开发用；生产用 systemd） |

### 8.2 systemd 单元（部署在 `/etc/systemd/system/`）

```ini
# photoframe-web.service
[Unit]
Description=iEvan PhotoPainter Web Admin
After=network-online.target

[Service]
User=renge
WorkingDirectory=/opt/photoframe
Environment=PHOTOFRAME_HOME=/opt/photoframe
ExecStart=/opt/photoframe/venv/bin/photoframe web --port 8080
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

```ini
# photoframe-refresh.service
[Unit]
Description=iEvan PhotoPainter Refresh Job
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=renge
WorkingDirectory=/opt/photoframe
Environment=PHOTOFRAME_HOME=/opt/photoframe
ExecStart=/opt/photoframe/venv/bin/photoframe refresh
TimeoutStartSec=600
```

```ini
# photoframe-refresh.timer
[Unit]
Description=iEvan PhotoPainter 4-hour Refresh Timer

[Timer]
OnCalendar=00/4:00:00
Persistent=false
AccuracySec=1m
Unit=photoframe-refresh.service

[Install]
WantedBy=timers.target
```

- 定时器文件名必须与被触发的服务同名（`photoframe-refresh.timer` → `photoframe-refresh.service`）；命名为 `photoframe.timer` 会因找不到 `photoframe.service` 而启动失败。

- `OnCalendar=00/4:00:00` 即 00/04/08/12/16/20 点整；`Persistent=false` 确保关机错过的触发点不补刷。
- 后台「立即刷新」按钮通过调用同一套 CLI 入口实现（加锁互斥）。

### 8.3 首次部署步骤（概要）

1. 读卡器到位 → 电脑烧录 Raspberry Pi OS Lite 64-bit，Imager 预配置：主机名 `ievan`、2.4G Wi-Fi、SSH、用户名密码、时区 Asia/Shanghai；改 `config.txt` / `cmdline.txt`（§3.3）。
2. 插卡上电 → 串口确认启动日志 / `ping ievan.local`。
3. SSH 登录 → 安装依赖、部署 `/opt/photoframe`。推荐先在开发 PC 运行一次 `python deploy/setup_ssh_key.py`（生成 `~/.ssh/id_ed25519_ievan` 并在终端输入一次 SSH 密码安装公钥到相框 `~/.ssh/authorized_keys`），之后 `python deploy/deploy_to_frame.py --host 192.168.3.6 --user renge` 即可免密部署（密钥认证优先，失败才提示密码；自动完成：必要时升级官方最新 rclone → 上传代码 → 更新 config.yaml（rclone_bin/rclone_source/ina219_address）→ 安装 smbus2 → 重启 Web 服务 → 校验 `/photos` 已为 302 → 同步 → 刷屏；全过程写入 `deploy/last_deploy.log`）。
4. 配置 rclone OneDrive：按 §8.4 注册 Azure 应用并在 Web 后台「OneDrive 授权」页完成设备码一键授权（或在电脑上 `rclone authorize "onedrive"` 后粘贴 token JSON / 拷贝 `rclone.conf`），并在后台「设置 → 浏览 OneDrive 并选择目录」选定相册目录（如 `onedrive:i颖`），验证首次 `photoframe sync`。
5. 手动跑 `photoframe refresh --force` 验证刷屏。
6. 启用 `photoframe-web.service` 与 `photoframe-refresh.timer`；浏览器打开 `http://ievan.local:8080` 验收。
7. （可选）安装 Tailscale 实现外网访问后台与 SSH。

### 8.4 OneDrive 应用注册与授权配置（设备码一键授权，推荐）

> 实现对应 v1.4/v1.5：Web 后台设备码一键授权支持公共客户端（无 `oauth_client_secret`），授权一次后由 rclone 自动刷新 token，无需定期轮换密钥。

#### 8.4.1 为什么自建 Azure 应用

- rclone 共享的公共 `client_id` 正在被淘汰（rclone 源码提示共享 `client_id` 将在 2026 年内停用，2027-04-01 起严格限流），不适合长期使用；
- 自建应用可启用**公共客户端流程（Device Code Flow）**：不创建客户端密码就不存在“最长 2 年过期需手动轮换”的问题；
- 不要与多台设备共用同一份 token，也不要把 `config/config.yaml`、`rclone.conf` 提交进 Git（`.gitignore` 已忽略）。

#### 8.4.2 一次性配置步骤（Azure 门户）

1. **准备可用的 Azure 租户**：使用个人微软账号登录 `https://portal.azure.com`（或 `https://entra.microsoft.com`）。若报「所选的用户帐户在租户 “Microsoft Services” 中不存在，且无法访问应用程序 `c44b4083-3bb0-49c1-b47d-974e53cbdf3c`」：用同一账号到 `https://azure.microsoft.com/free`（或 `https://signup.azure.com`）注册免费 Azure 账户以创建新租户（默认目录），再用无痕窗口登录门户并确认右上角已切到该新租户。注册时：
   - 「国家/地区」必须与电话区号一致（中国大陆选「中国」+86；香港选「香港特别行政区」+852），否则会提示「电话号码无效」；该选项后续不可更改，按真实账单地址填写；
   - 出现「此体验处于预览状态，在你的区域不可用 / 仍然可以使用当前体验完成注册」时，点击「转到当前注册门户」继续即可；
   - 应用注册本身免费；若需绑定银行卡验证身份，注意不要创建付费资源。
2. **注册应用**：应用注册 → 新注册：
   - 名称：任意（如 `iEvan PhotoPainter`）；
   - 支持的账户类型：**任何组织目录中的账户和个人 Microsoft 账户**（Multitenant + personal）；
   - 重定向 URI：设备码流程不依赖回调，可不添加平台；如添加平台，可选「移动和桌面应用程序」（或 Web）并填 `http://localhost:53682/`（与 rclone 默认回调一致）；
   - 注册后在「概述」复制 **应用程序(客户端) ID**。
3. **开启公共客户端流**：应用左侧「身份验证」（Authentication）→ 页面底部「高级设置」（Advanced settings）→ **允许公共客户端流 = 是** → 顶部「保存」。
4. **不创建客户端密码**（推荐）：不需要在「证书和密码」中新建密码，公共客户端无密码过期问题。
   - 备选：若使用机密客户端，可创建客户端密码并填入 `oauth_client_secret`；密码最长 2 年（站内通常 90 天 / 1 年 / 2 年 / 自定义最多 24 个月），需到期前轮换：建新密码 → 更新 `config.yaml` → 后台重新授权验证 → 删除旧密码。**不推荐**，除非有特殊限制必须用 secret。
5. **添加 Microsoft Graph 委托权限**：应用左侧「API 权限」→ 添加权限 → Microsoft Graph → 委托的权限，添加：
   - `Files.Read`、`Files.ReadWrite`、`Files.Read.All`、`Files.ReadWrite.All`、`offline_access`、`User.Read`；
   - **不要申请 `Sites.Read.All`**（v1.7 实测）：它是 SharePoint 权限，个人 Microsoft 账号在同意环节会直接返回 `server_error`（浏览器侧常被误显示为「验证码已过期」）；本项目设备码授权 scope 已固定为上述 6 项；
   - 如页面提供「代表 <目录> 授予管理员同意」按钮，建议点一下（仅影响自建新租户）。

#### 8.4.3 `config/config.yaml` 配置示例

```yaml
# OneDrive 设备码一键授权（公共客户端，不创建客户端密码）
oauth_client_id: "你的应用程序(客户端)ID"
oauth_tenant: consumers       # 个人版 OneDrive 用 consumers（仅个人账号）；工作/学校账号用 organizations 或具体租户 ID；通用用 common
# oauth_client_secret: 留空或删除本行（公共客户端；填写则按机密客户端模式，secret 会过期）

rclone_bin: /usr/bin/rclone   # 建议使用官方最新版（见 §8.4.6：Debian 自带 rclone 1.60 下载个人版 OneDrive 会 401）
rclone_source: "onedrive:i颖"  # 相册目录：可在 Web 后台「设置 → 浏览 OneDrive 并选择目录」直接选
rclone_config: /home/renge/.config/rclone/rclone.conf   # 相框；Windows 本机测试填本机路径
display_mode: epd             # PC 模拟填 sim
sync_timeout: 300
ina219_address: "0x43"        # 电量计 INA219 的 I²C 地址（PhotoPainter B 实测 0x43，非 0x40）
```

- `config/config.yaml` 若包含 secret 需设为权限 600；放到相框时与运行用户保持同一用户/同一路径（见 FR-1a）；
- 未配置 `rclone_source` 时授权仍可保存成功，但后台无法自动执行同步验证。

#### 8.4.4 完成授权（无需 SSH / 无需命令行）

1. 设置管理员密码并启动 Web 后台：
   ```bash
   photoframe passwd --root /opt/photoframe          # 交互输入，至少 6 位
   photoframe web --port 8080                        # 生产由 systemd 管理（§8.2）
   ```
   （PC 本机测试若 8080 被占用，可加 `--port 8081`；地址变更为 `http://127.0.0.1:8081`。）
2. 登录 `http://ievan.local:8080` → **OneDrive 授权**；页面显示「当前模式：公共客户端（无 oauth_client_secret）」。
3. 点击「生成授权验证码」：页面显示 8 位验证码和微软授权链接（`https://microsoft.com/devicelogin` 等）。
4. 用手机或电脑浏览器打开链接，输入验证码，登录拥有 OneDrive 照片的微软账号并点「接受」。
5. 后台自动轮询完成授权：换取 token → 调用 Graph `/me/drive` 取 `drive_id`/`drive_type` → 更新 `rclone.conf`（自动备份 `.bak`、权限 600；若配置不存在则新建 `[onedrive]` 段；无 secret 时移除旧 `client_secret` 字段）→ 自动执行一次同步验证 → 页面显示「设备码授权成功，同步验证通过」，并清除 `sync_auth_failed`。
6. 若需在相框上验证首次同步：`photoframe sync --root /opt/photoframe` 或后台/日志确认。

#### 8.4.5 授权有效期与维护

- 公共客户端模式无客户端密码过期问题；refresh token 由 rclone 每次同步（每 4 小时）自动刷新保持活跃；
- 仍需重新授权的场景：修改微软账号密码/强制登出、撤销应用授权、微软账号风控或策略变更；届时后台「OneDrive 授权」页会提示「授权已失效」，重新生成验证码授权即可，期间**不删除本地照片/归档**、继续轮播；
- 机器出站需允许 HTTPS 访问 `login.microsoftonline.com`、`graph.microsoft.com` 及 rclone 所需 OneDrive 端点；
- `sync_auth_failed` 提示按 FR-1a：失败/超时/认证失败均不执行本地清理。

#### 8.4.6 排障对照

| 现象 | 处理 |
|---|---|
| Azure 门户登录报租户 `Microsoft Services` 不存在/无权访问应用 `c44b4083-...` | 用同一账号注册免费 Azure 账户创建自己的租户，或在无痕窗口正确选择目录/账号（§8.4.2 第 1 步） |
| Azure 注册提示「电话号码无效」 | 检查「国家/地区」与电话区号是否一致（中国 ↔ +86，香港 ↔ +852） |
| Azure 注册提示「预览状态，在你的区域不可用」 | 点「转到当前注册门户」继续，不影响注册 |
| 授权页提示尚未配置 `oauth_client_id` | 按 §8.4.2~8.4.3 注册应用并填写 `config/config.yaml` |
| 授权失败 `invalid_client` / `unauthorized_client` / `AADSTS... public client` | 确认「允许公共客户端流 = 是」已保存；公共客户端模式不要填写错误/已删除的 `oauth_client_secret` |
| 授权成功但缺少 `refresh_token` | 确认 API 权限包含 `offline_access` 且用户同意授权 |
| 授权成功但同步验证失败（认证类） | 确认 rclone 使用同一 `client_id`/`rclone.conf`（后台会自动写入）；若 rclone 版本过旧请升级 |
| 授权成功但同步验证失败（rclone 未安装/路径错/`rclone_source` 未配置） | token 已保存；修复 `rclone_bin`/`rclone_source`/`rclone_config` 后再次同步即可 |
| 验证码过期/被拒绝 | 回到授权页重新「生成授权验证码」 |
| 浏览器一直提示「代码已过期」（但重新生成后立刻输入仍如此） | 实际是同意环节失败：检查是否申请了个人账号不支持的 `Sites.Read.All`（会返回 `server_error`），或浏览器旧页面缓存；用无痕窗口重试，或改用授权码 + PKCE 链接（`http://localhost:53682` 回调） |
| 授权成功、能列出目录（`rclone lsd` / `about` 正常），但下载文件报 `unauthenticated: Unauthenticated`（HTTP 401，内容主机 `my.microsoftpersonalcontent.com`） | Debian 自带的 rclone 1.60.1-DEV 过旧，跳转下载时仍携带 `Authorization` 头被拒；安装官方最新版 arm64 构建到 `/usr/local/bin/rclone`（`downloads.rclone.org/rclone-current-linux-arm64.zip`），并确认 `rclone_bin` 指向新版 |
| 同步把大量视频/大文件拉下来撑爆 TF 卡 | 确认 `rclone_source` 指向的是照片目录；`build_sync_command` 已限制仅同步 jpg/jpeg/png/heic/heif 且单文件 ≤50MB |

---

## 9. 非功能需求（NFR）

| 项 | 要求 |
|---|---|
| 性能 | 定时任务除同步/刷屏外总耗时 ≤ 120s；单张转码 ≤ 30s（Zero 2W 实测为准）；Web 页面首屏 ≤ 2s（局域网） |
| 内存 | Web 服务常驻 ≤ 120MB；刷新任务峰值 ≤ 200MB |
| 存储 | 原图归档与 OneDrive 照片一一对应（删除后自动释放）；缓存默认上限 500 张 BMP（约 575MB，可清空重建）；数据库备份保留 7 份；日志 ≤ 30 天 |
| 可靠性 | 断网、同步失败、单张坏图均不阻塞轮播；断电后状态可恢复、不重复显示已看完的图（同一轮内） |
| 可维护性 | 模块解耦（sync / render / selector / display / web）；有 PC 模拟模式；单元测试覆盖选图与转码核心逻辑 |
| 可观测性 | 每个任务关键步骤有日志与耗时；后台可查看同步/刷新/电量/当前图/下次刷新时间 |
| 安全 | 见 §5.10 |
| 可用性 | 后台中文界面；iPhone/桌面浏览器均可操作（响应式布局） |

---

## 10. 验收标准（Acceptance Criteria）

| 编号 | 验收内容 |
|---|---|
| AC-1 | 烧卡上电后串口能看到启动日志；`ping ievan.local` 通；浏览器能打开 `http://ievan.local:8080` 并登录 |
| AC-2 | 在 OneDrive 相册文件夹新增一张 JPG/HEIC 后，触发同步能在后台照片库看到该照片 |
| AC-3 | 定时任务在非静音整点自动完成「同步 → 选图 → 转码 → 刷屏」，屏幕显示变化并留下完整日志 |
| AC-4 | 静音时段（23:00–07:00）到点的 00/04 触发不刷新、不补刷，日志有「跳过」记录 |
| AC-5 | 连续多轮选图：一轮内不重复；新一轮首张不与上一张相同；停用照片不再出现 |
| AC-6 | 任意竖图默认按「填充居中裁剪」输出；后台调整旋转（0/90/180/270 快捷与任意角度）、缩放、位置并保存后，预览与刷屏结果一致；恢复默认可还原 |
| AC-7 | 断网/OneDrive 失败时仍能用本地照片轮播；后台显示最后同步时间及错误；恢复后自动继续 |
| AC-8 | 后台的「立即刷新 / 换下一张 / 立即同步 / 重新转码」均可用且不会与定时任务并发冲突 |
| AC-9 | 后台日志页可查看、筛选、下载日志；设备状态显示电量/充电（INA219）、当前图、下次刷新时间 |
| AC-10 | 断电重启后：屏幕保留原图、时间正确（RTC/NTP）、选图队列与设置不丢 |
| AC-11 | 对任意照片执行旋转/裁剪/缩放/停用/恢复、清空转码缓存后：`archive/` 中原图哈希与内容始终不变，缓存可从归档完整重建，裁剪/旋转等设置不丢失 |
| AC-12 | 在 OneDrive 删除一张照片后：下一次同步成功会自动清理该照片的本地原图、归档、缓存与记录，它不再参与选图；若该次同步失败/断网，本地照片与归档保持不变，待下次成功同步再清理 |
| AC-13 | 当 `rclone.conf` 中的 token 失效时：同步失败但本地照片/归档不删除且继续轮播，后台醒目提示「OneDrive 授权已失效」并显示最后成功同步时间；通过后台「OneDrive 授权」重新授权（推荐：设备码一键授权；备用：粘贴新的 token JSON 或上传 `rclone.conf`）后自动同步成功、提示消除；设备码授权使用公共客户端（无 `oauth_client_secret`）时 `rclone.conf` 不包含 `client_secret` 字段且可正常刷新；页面与日志中不出现 token |

---

## 11. 里程碑

| 阶段 | 内容 | 前置条件 |
|---|---|---|
| M1 | PC 模拟骨架：项目结构、选图器、六色转码 + 预览、CLI `simulate`、单元测试 | 无（不依赖硬件） |
| M2 | 设备端：rclone 同步与授权维护（认证失败识别、配置备份、重新授权写入）、照片库入库/归档/清理、转码缓存、刷新管线与调度、刷屏驱动适配（PWR=GPIO27）、systemd 服务/timer 实机验证 | 读卡器、电源、2.4G Wi-Fi（离线部分已完成，实机刷屏待硬件） |
| M3 | Web 后台完整功能（照片库、旋转/裁剪预览、设备状态、操作、日志、设置、OneDrive 授权/重新授权页面）+ 验收 AC-1~AC-13 | M2 |
| M4 | 送礼收尾：默认纪念图、Tailscale 外网访问、可选升级项 | M3 |

---

## 12. 决策记录

| 日期 | 决策 | 结论 |
|---|---|---|
| 2026-12-17 | 架构 | 相框直连 OneDrive（rclone 在相框上），Web 后台跑在相框本机；不依赖用户服务器 |
| 2026-12-17 | 照片导入 | OneDrive 共享相册文件夹（她通过 iPhone OneDrive App 放入） |
| 2026-12-17 | 竖图处理 | 默认「填充」居中裁剪；后台支持单张缩放/裁剪位置设置与六色模拟预览 |
| 2026-12-17 | 供电与刷新 | 常插电；每 4 小时整点刷新；默认夜间静音 23:00–07:00（跳过不补刷） |
| 2026-12-17 | 选图 | 默认洗牌轮播（一轮内不重复、避免连续相同），可切换纯随机 |
| 2026-12-17 | 后台地址 | 主机名 `ievan`，访问地址 `http://ievan.local:8080` |
| 2026-12-17 | 旋转 | 后台支持单张旋转（0/90/180/270 快捷 + 任意角度），旋转后按填充模式裁剪，纳入缓存键与六色预览 |
| 2026-12-17 | 非破坏性 | 编辑（旋转/裁剪/缩放/停用）只存参数、不改原图；归档只读；后台不提供删除按钮；缓存可重建 |
| 2026-12-17 | 删除语义 | 不设开关：OneDrive 为唯一事实源，`rclone sync` 后仅在一次同步成功时自动清理已从 OneDrive 删除的照片（本地原图、归档、缓存、DB 记录、选图队列）；同步失败不清理 |
| 2026-12-17 | OneDrive 授权维护 | 相框使用独立 token、统一运行用户与 `--config`、所有 rclone 调用串行并同步前备份配置；识别认证失败后不删本地照片、后台提示并提供「重新授权」（粘贴 token JSON 或上传 `rclone.conf`，写入前校验/备份/600 权限，写入后自动同步验证）；可选提醒留待 M4 |
| 2026-12-17 | 设备码一键授权 | Web 后台新增微软 Device Code Flow：页面生成验证码/授权链接并自动轮询，换取 token 后写入 rclone.conf（同步 client_id/client_secret/drive_id/drive_type）并自动验证同步；使用自建 Azure 应用（config.yaml 配置 oauth_*）；保留 token JSON 与 rclone.conf 上传作为备用方式 |
| 2026-12-18 | 授权权限与租户 | 设备码 scope 去掉 `Sites.Read.All`（个人账号不支持，导致同意环节 `server_error`）；个人版 OneDrive 的 `oauth_tenant` 用 `consumers`（最小权限面） |
| 2026-12-18 | rclone 版本 | Debian 自带 rclone 1.60.1-DEV 下载个人版 OneDrive 报 401 `Unauthenticated`；部署改用官方最新 arm64 构建（v1.76.1，安装到 `/opt/photoframe/bin/rclone`，无需 sudo，`config.yaml` 的 `rclone_bin` 指向该路径） |
| 2026-12-18 | 大图内存优化 | 26MP 手机照片（6240×4160）在 512MB 内存设备上整图解码会导致 OOM：入库扫描只读文件头取尺寸（`image_dimensions`），缩略图用 JPEG draft 按缩小尺寸解码，`load_image` 去除多余整图拷贝（EXIF 方向为 1 时不再复制）；满足 §9 刷新峰值 ≤200MB 要求 |
| 2026-12-18 | 同步过滤 | `rclone sync` 仅同步 jpg/jpeg/png/heic/heif（`--include` 先于 `--exclude "*"`）并限制单文件 ≤50MB，防止视频/大文件撑爆 TF 卡 |
| 2026-12-18 | 相册目录配置 | `rclone_source` 支持 Web 后台「设置 → 浏览 OneDrive 并选择目录」逐级选择（rclone lsjson），写回 `config.yaml`（保留其他键与注释，原子写入 600），也支持手动填写；相册目录改为 `onedrive:i颖` |
| 2026-12-18 | Web 后台补齐（v1.7） | 补齐 FR-7：概览（当前图缩略图、电量 INA219/充电、运行时长、SD 剩余、操作按钮、最近展示）、照片库（缩略图网格、筛选、启用/停用、分页）、单张调整（拖拽画布 + 旋转滑块/快捷角度 + 缩放 + 六色预览 + 保存/恢复默认/仅重刷当前图）、日志页（倒序/级别筛选/行数/下载/自动刷新）、设置页（刷新间隔、静音、选图模式、自动同步、改密、默认图上传、全部恢复默认、清空缓存、相册目录）、DB 每日轻量备份（保留 7 份）；所有写操作记审计（含操作人） |

> v1.1 修订：新增单张旋转（§5.3、§5.7、§6、§7.3、AC-6）与原图归档（§4.1、§5.1、§5.11、AC-11）。
> v1.2 修订：删除语义改为跟随 OneDrive 自动清理（§5.1、§5.9、§5.11、§7.1、AC-12），rclone 改回 `sync`；编辑操作仍保持非破坏性。
> v1.3 修订：补充 OneDrive 授权维护与后台重新授权（§4.4、FR-1a、FR-7、FR-9、§6、§8.1、AC-13、M2/M3）。
> v1.4 修订：OneDrive 授权新增设备码一键授权（Device Code Flow）（§4.4、FR-1a、FR-7、§12）。
> v1.5 修订：设备码授权支持公共客户端（`oauth_client_secret` 可选，推荐不创建客户端密码，免去 2 年密码轮换）（FR-1a、FR-7）。
> v1.6 修订：新增 §8.4 OneDrive 应用注册与授权配置（Azure 应用注册步骤、公共客户端流、权限清单、config.yaml 示例、设备码授权操作、有效期维护、排障对照），并更新 §8.3 第 4 步与 AC-13。
> v1.7 修订（2026-12-18）：同步仅取支持图片格式并限 50MB（FR-1）；设备码 scope 去掉 `Sites.Read.All`、个人账号租户用 `consumers`（§8.4）；补 rclone 版本排障（§8.4.6）；Web 后台补齐相册目录选择器、日志/设置/照片库/单张调整等 FR-7 全部页面（§5.7）；`ina219_address` 配置（§8.4.3）；DB 每日备份。

---

## 13. 待确认与后续可选

**待确认**
1. OneDrive 账号与具体相册文件夹路径（已确定：个人版 OneDrive 的 `onedrive:i颖`；iPhone OneDrive App 就绪情况待确认）。
2. 相框所在地的 2.4GHz Wi-Fi SSID / 密码 / 摆放位置（如在她家，需要能连上）。
3. 静音时段默认 23:00–07:00 是否接受（如需调整时间点直接改设置）。
4. 是否需要 Tailscale 以便出门在外查看后台/日志（推荐，免费）。
5. 读卡器与 5V/2.5A 电源到位时间；套装是否含电池。
6. 是否制作 100 天纪念日专属默认图/文案。

**后续可选**
- 手机网页上传通道（不经过 OneDrive，作为国内网络不稳时的备用入口）。
- 「上传后立即显示这张」「照片标题/日期角标」。
- 用用户服务器做二级备份或外网入口。
- 无网络时自动开启兜底热点（`ievan-setup`），用于现场换网/排障（见 §3.3.1）。
- 多设备管理。
