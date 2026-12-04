# Microsoft Rewards 桌面助手 (MicrosoftAutoRewards)

[![Release](https://img.shields.io/github/v/release/GZ2z2z/MicrosoftAutoRewards?style=flat-square&logo=github)](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4?style=flat-square&logo=windows)](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/github/license/GZ2z2z/MicrosoftAutoRewards?style=flat-square)](./LICENSE)

面向 Windows 10 / 11 桌面与云服务器的 **Microsoft Rewards 原生桌面端自动化工具**（单文件 `.exe` 开箱即用）。采用 **API 优先轻量化架构**、**反风控隐身浏览器策略** 与 `pywebview` 现代 Fluent 桌面界面，全面覆盖 **零浏览器状态检测、移动端 App 零浏览器签到与阅读、Bing 拟真桌面搜索、Daily Set / `/earn` 日常任务与打卡、Edge 30 分钟浏览、待领积分自动领取** 及 **多账号防风控错峰定时调度**。

---

## 核心特性

### 1. API 优先与零浏览器轻量化检测
- **零浏览器实时检测（API-First Inspect）**：开启「API 优先状态检测」后，优先通过 `rewards.bing.com/api/getuserinfo` 与移动端 `/dapi/me` 接口直接组装完整任务快照（积分、连胜、搜索进度、Daily Set、日常任务、移动签到及阅读进度），**全程零浏览器启动**。
- **CDP Cookie 安全桥接**：当首次运行或 Cookie 过期回退至 Edge 浏览器时，通过 Chrome DevTools Protocol (`Network.getAllCookies`) 提取当前会话 Cookie，并调用 **Windows DPAPI** 加密保存至 `profiles/<账号ID>/web_cookies.bin`（绝不暴力破解 Edge 本地 SQLite 数据库）。
- **页内同源 API 核验**：浏览器运行期间通过同源 `fetch('/api/getuserinfo?type=1')` 毫秒级核验搜索与卡片完成状态，大幅减少冗余页面刷新，且天然兼容中英文界面。

### 2. 反风控移动端 App 签到与阅读（零浏览器 DAPI）
- **独立零浏览器执行（Phase 0）**：移动端每日签到与 Read-to-Earn（阅读赚积分）在启动桌面 Edge 之前独立通过 DAPI 完成，并与桌面任务之间保留随机自然间隔，避免移动端与桌面端同秒并发请求；仅在首次缺少 OAuth 令牌时借用 Edge 完成自动授权。
- **严禁跨区探测与身份漂移**：始终以 `/dapi/me` 返回的账号权威区域及匹配语言头（如 `cn -> zh-hans`）执行，彻底移除多国家轮询与 `SAAndroid -> BingAndroid` 身份切换；跨区迁移过渡期安全跳过不触发风控。
- **独立设备指纹与 TLS 模拟**：结合 `curl_cffi` 模拟真实浏览器 TLS 指纹，为每个账号持久化独立的 Android 设备配置（`mobile_device.json`：独立 UA / 机型 / `X-Rewards-DeviceId`），OAuth 刷新与 DAPI 请求全程携带真实移动端请求头。
- **拟真阅读节奏**：Read-to-Earn 采用 `18–42` 秒人类随机间隔（可配置且随时响应停止），遇到已满额或 `p == 0` 立即停止。

### 3. 云端 Win11 Edge 隐身执行与搜索防冷却
- **单一一致会话模式**：全程在单一浏览器模式（默认 `background_window` 后台窗口或 `visible` 可见窗口）下运行，杜绝半途从 `headless` 切换到有头窗口的指纹突变；移除服务器容器风控标志（如 `--no-sandbox`、`--disable-extensions`）和可检测的 `navigator.webdriver` / `document.hidden` 属性伪造；后台窗口采用正常屏幕内坐标与按配置文件确定的合理分辨率，通过 `HWND_BOTTOM + WS_EX_NOACTIVATE` 置于底层不抢焦点。
- **拟真 Bing 搜索与防 15 分钟冷却**：
  - 真实定位必应搜索框 `#sb_form_q` 逐字输入（`35–110ms` 随机打字延迟），回车或偶发点击联想词提交；默认 `20–45` 秒随机搜索间隔，每 `3–4` 次为一小批，约 30% 概率自然点击普通搜索结果并停留 `5–12` 秒。
  - **动态热词 + 30 天去重**：自动拉取必应新闻 RSS / 搜索联想当日热词，配合内置 220+ 中文日常词库与每账号 30 天滚动去重记录（`data/used_keywords_<账号ID>.json`）。
  - **首次零增长冷却熔断**：实时核验当前搜索限额（如 `15 / 60 / 90` 分），一旦检测到批次积分零增长立即停止，绝不硬撞必应 15 分钟冷却墙。
- **Daily Set / `/earn` / Edge 浏览 / 自动领取**：优先使用原生 Selenium 拟真点击（`ActionChains`），自动求解新版与传统测验/投票/拼图；Edge 30 分钟浏览采用 20+ 真实 MSN / Bing / Microsoft 页面随机轮换与拟真滚动间隔；自动领取兼容中英文按钮并严格限定在领取弹窗 `[role="dialog"]` 内操作。

### 4. 多账号同 IP 防风控调度与直观桌面体验
- **同 IP 多账号错峰保护**：内置每日随机启动抖动（默认 `0–30` 分钟，按日持久化于 `data/schedule_state.json`）与多账号间随机冷却间隔（默认 `8–20` 分钟），避免云端同 IP 多账号整点齐发。
- **打开软件绝不自动开跑**：默认关闭「启动软件时自动补跑今日未完成任务」（`auto_run_on_launch: false`），日常打开桌面界面保持安静待机，仅在你手动点击开始、软件常驻期间自然跨过当日设定时间、或由 Windows 计划任务 `--silent-run` 唤醒时执行。
- **秒级即时停止按钮**：全链路 9 个引擎模块、编排器、多账号冷却间隔与后台调度器均支持可中断等待；点击 **「停止」** 按钮立即中止任务并异步强制释放阻塞中的 WebDriver / Edge 进程（通常 `< 1.5s`），且完整保留当日已获取积分与状态记录。
- **清爽重排的 Fluent 桌面界面**：侧边栏 + 自适应卡片栅格布局，设置页清晰划分为「基础调度」「防风控节奏」「浏览器与接口」「系统维护与集成」四大分组，兼容 `1024×700` 至 `1440×900+` 分辨率，文字清爽不堆叠。

### 5. 工程级可靠性与安全加固
- **原子写入与配置防损坏**：所有配置与状态文件通过临时文件 + `fsync` + `os.replace` 原子落盘；读取异常时自动重试并保留 `.corrupt.bak` 备份，绝不覆写破坏已有配置。
- **DPAPI 凭据加密与跨进程锁**：`mobile_oauth.json`（自动从旧版明文无缝迁移）与 `web_cookies.bin` 均由 Windows DPAPI 加密保护；跨进程 `ProfileLock` 与 `.login_session.json`（PID + 启动时间校验）确保定时任务、缓存清理与手动登录窗口互不干扰。
- **安全缓存清理与优雅退出**：清理缓存时保留登录态、`Edge Wallet` 与 `Edge Shopping` 数据；退出程序时优雅停止调度器、编排器与系统托盘；日志使用 `RotatingFileHandler`（`5MB × 3`）防止磁盘膨胀；Windows 计划任务通过 System32 绝对路径与 Base64 `-EncodedCommand` 注册，并自动避让开机托盘自启冲突。

---

## 快速开始

### 方式一：直接下载桌面端 `.exe`（推荐）

1. 前往 [GitHub Releases](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest) 下载最新的 `MicrosoftRewardsDesktop.exe`。
2. 将 `MicrosoftRewardsDesktop.exe` 放在独立文件夹中双击运行（同级目录会自动生成 `data/`、`profiles/`、`logs/`）。
3. 点击顶部 **「+ 新增账号」** 或 **「打开 Edge 登录」**，在弹出的独立 Edge 窗口中登录微软账号，完成后**手动关闭该 Edge 窗口**。
4. 点击 **「实时检测状态」**：首次会通过 Edge 完成检测并自动导出加密 CDP Cookie，后续检测即可实现零浏览器秒级刷新。
5. 点击 **「立即执行全部」** 测试运行，或前往 **「定时与设置」** 调整防风控参数并保存 Windows 后台计划任务。

### Windows 11 云服务器部署与旧版本升级建议

- **平滑升级**：直接用新版 `MicrosoftRewardsDesktop.exe` 替换旧版 `.exe` 即可，保留原有 `data/` 与 `profiles/` 目录：
  - 旧版明文 `mobile_oauth.json` 会在首次读取时自动无缝迁移为 Windows DPAPI 加密格式。
  - 原有 `app_config.json` 会自动合并新增的防风控默认项，无需手动重配账号。
- **首次 Cookie 捕获**：升级后对每个账号点击一次 **「实时检测状态」**（或执行一轮任务），即可自动生成 `web_cookies.bin`，之后即可启用 API 零浏览器检测。
- **云端双账号推荐设置**：
  - 开启 **「API 优先状态检测」**，保持 **「启动软件时自动补跑」** 为关闭状态。
  - 浏览器执行模式保持默认 **`background_window`**（兼顾 Edge 30 分钟浏览与单会话指纹一致）。
  - 搜索间隔保持 **`20–45` 秒**，每日启动随机抖动 **`30` 分钟**，多账号冷却间隔 **`8–20` 分钟**。

---

### 方式二：从源码运行与打包

#### 1. 环境准备
- Windows 10 / 11
- Microsoft Edge 浏览器
- Python 3.10+（推荐 Python 3.12）

```bash
git clone https://github.com/GZ2z2z/MicrosoftAutoRewards.git
cd MicrosoftAutoRewards
pip install -r requirements.txt
```

#### 2. 启动桌面端

```bash
python main.py
```

#### 3. 命令行参数（支持源码与打包后的 `.exe`）

```bash
# 启动并最小化到系统托盘（常驻内置定时调度器）
python main.py --tray

# 后台静默执行一次定时自检打卡（供 Windows 计划任务调用）
python main.py --silent-run

# 强制执行一轮定时循环（忽略今日已完成标记及定时开关）
python main.py --silent-run --force

# 验证配置与运行环境并输出 JSON 后退出（冒烟测试）
python main.py --dry-check

# CLI 实时检测指定账号状态（遵循 API 优先与当前配置）
python main.py --cli-inspect default

# CLI 执行指定账号全部或指定模块（逗号分隔：daily_set,earn_tasks,mobile_checkin,edge_browse,bing_search,auto_claim）
python main.py --cli-run default
python main.py --cli-run default --modules mobile_checkin
python main.py --cli-run default --modules daily_set,bing_search

# CLI 打开独立 Edge 窗口登录指定账号
python main.py --cli-login default
```

#### 4. 运行离线测试套件

```bash
python -m unittest discover -s tests -v
```

#### 5. 打包单文件 `.exe`

```bash
python build_exe.py
```

构建完成后会在 `dist/MicrosoftRewardsDesktop.exe` 生成独立单文件可执行程序（自动打包 `selenium`、`curl_cffi`、`pywebview`、`pystray` 及前端静态资源）。

---

## 目录结构

```text
MicrosoftAutoRewards/
├── main.py                      # 桌面端 / 托盘 / 静默定时 / CLI 统一入口与优雅退出
├── build_exe.py                 # PyInstaller 单文件打包脚本
├── requirements.txt             # Python 依赖清单（含 curl_cffi / selenium / pywebview 等）
├── app/
│   ├── config.py                # 原子 JSON 读写、线程安全配置变更与多账号路径管理
│   ├── logger.py                # RotatingFileHandler 日志轮转与 UI 实时日志流
│   ├── models.py                # 账号、卡片任务与 DailySnapshot 数据模型
│   ├── engine/
│   │   ├── rewards_api.py       # DPAPI 加密、curl_cffi 会话、CDP Cookie 桥接与零浏览器检测
│   │   ├── browser.py           # Win11 Edge 隐身配置、Z-order 后台窗口与进程清理
│   │   ├── inspector.py         # 同源 API 优先 + 中英双语 DOM 回退状态解析
│   │   ├── searcher.py          # 拟真搜索框输入、微批次搜索与首次零增长冷却熔断
│   │   ├── daily_tasks.py       # Daily Set / Earn 日常任务与周期打卡执行器
│   │   ├── solvers.py           # 原生点击 Quiz / 投票 / 拼图 / 对话式测验求解器
│   │   ├── mobile_checkin.py    # 零浏览器 OAuth2 + DAPI 每日签到与拟真 Read-to-Earn
│   │   ├── edge_browse.py       # Edge 30 分钟浏览打卡（多站点轮换 + API 进度检测）
│   │   ├── claimer.py           # 中英双语待领积分自动领取（限定 dialog 范围）
│   │   └── orchestrator.py      # Phase 0 移动 + 单会话桌面编排、跨进程锁与即时停止
│   ├── scheduler/
│   │   ├── daemon.py            # 随机抖动、多账号冷却、启动防自动跑与周期取消
│   │   └── win_task.py          # 安全计划任务注册（EncodedCommand）与无损缓存清理
│   └── ui/
│       ├── bridge.py            # 线程安全 pywebview 前后端桥接与 mtime 缓存轮询
│       ├── tray.py              # 系统托盘图标与菜单管理
│       ├── assets/icon.ico      # 应用图标
│       └── web/                 # Fluent UI 前端资源 (index.html / app.js / styles.css)
├── data/
│   └── keywords.py              # 动态必应热词拉取、220+ 日常词库与 30 天滚动去重
└── tests/                       # 离线单元测试与静态风控审计套件
```

---

## 换机迁移说明

1. **可直接迁移的内容**：将 `MicrosoftRewardsDesktop.exe` 与 `data/` 复制到新电脑同一目录，即可保留多账号列表、定时设置与历史状态记录。
2. **绑定本机 Windows 用户的加密数据（不可跨机直接解密）**：
   - Edge 浏览器配置文件（`profiles/`）与本工具经 **Windows DPAPI** 加密存储的 `web_cookies.bin`、`mobile_oauth.json` 均绑定当前 Windows 用户凭据，无法跨机解密复用。
3. **换机步骤**：复制 `MicrosoftRewardsDesktop.exe` 与 `data/` 到新机 -> 打开软件为每个账号点击一次 **「打开 Edge 登录」** 并关闭窗口 -> 点击 **「实时检测状态」** 重新捕获本机加密 Cookie -> 在 **「定时与设置」** 保存一次以注册新机计划任务。

---

## 隐私与安全说明

- **本地加密与隔离**：`web_cookies.bin` 与 `mobile_oauth.json` 使用当前 Windows 用户级 **DPAPI (`CryptProtectData`)** 加密落盘；所有配置（`data/app_config.json`）、状态（`data/status_*.json`、`data/snapshot_*.json`、`data/schedule_state.json`、`data/used_keywords_*.json`）、浏览器配置（`profiles/`）及日志（`logs/`）均仅保存在本地并由 `.gitignore` 忽略。
- **网络通信透明**：程序仅与 Microsoft / Bing / MSN 官方域名通信（用于 Rewards 任务、OAuth/DAPI 签到，以及获取公开的必应新闻 RSS / 搜索联想当日热词），以及中性 TCP 连通性探测；**零第三方统计遥测，绝不上传任何账号凭据或搜索记录**。

---

## 免责声明

本项目仅供学习 Windows 桌面开发、浏览器自动化与网络协议分析使用。请合理控制自动化执行频率并遵守 Microsoft 服务条款；因使用本工具导致的账号异常或积分变动风险需由使用者自行承担。
