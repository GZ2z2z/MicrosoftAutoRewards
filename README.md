# Microsoft Rewards 桌面助手 (MicrosoftAutoRewards)

[![Release](https://img.shields.io/github/v/release/GZ2z2z/MicrosoftAutoRewards?style=flat-square&logo=github)](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4?style=flat-square&logo=windows)](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/github/license/GZ2z2z/MicrosoftAutoRewards?style=flat-square)](./LICENSE)

全新重构的 **Microsoft Rewards Windows 原生桌面端自动化工具**（单文件 `.exe` 开箱即用）。采用 `pywebview` 现代 Fluent 风格桌面界面与系统托盘常驻设计，集成 **Bing 动态上限搜索、`/earn` 每日任务与打卡活动智能完成、移动端 App 每日签到、Edge 浏览积分、待领积分自动领取** 以及 **全后台无感定时执行**。

---

## 核心特性

- **现代桌面端界面与系统托盘**
  - 基于 `pywebview` 构建 Fluent UI 桌面控制面板，支持积分趋势概览、模块进度追踪、实时日志流与单实例防重复打开保护。
  - 支持即时生效的「最小化到系统托盘」开关：开启时最小化常驻右下角托盘，取消勾选后点击右上角 `×` 立即完全退出程序。
- **多账号隔离与安全登录引导**
  - 顶部内置 **「+ 新增账号」** 与 **「登录账号」** 按钮，支持备注/邮箱编辑、重复邮箱校验及真实登录名展示，每个账号使用独立隔离的 Edge Profile（`profiles/`）。
  - 手动打开 Edge 登录窗口切换账号期间，后台定时调度器会自动跳过该账号并锁定保护浏览器窗口，**在你手动关闭 Edge 之前绝不会自动强关窗口**。
- **动态上限 Bing 搜索**
  - 自动探测账户实时搜索积分上限（如 `15` / `60` / `90` 分）与当前缺口，仅按剩余所需次数执行搜索，完成即止，避免无效请求与风控风险。
- **移动端 App 每日签到（Mobile Check-In）**
  - 集成微软 OAuth2 授权与移动端 DAPI 打卡接口（`Gamification_Sapphire_DailyCheckIn` / App Daily Check-In），支持多账号独立移动端凭据持久化（`mobile_oauth.json`），自动适配账号所属区域与出口 IP 参数并在无代理导致跨区风控受限时提示原因、避免调度空转重试。
- **Daily Set 与 `/earn` 任务智能识别**
  - 自动展开新版 `/dashboard` 默认折叠的「每日活动」「活动」区块并精准匹配完成态，正确识别 `/earn` 锁定态卡片避免误判漏项。
  - 自动处理 Daily Set 每日任务集、UrlOffer 浏览激励页、常规活动卡片及多阶段 Punchcard，跳过不可自动化子任务（如“条款和条件”“设定奖励目标”“搜索 7 天”“立即安装”）；内置 Quiz 自动求解器同时支持传统测验与新版必应对话式卡片测验（`.btq_main` / 下一题 / 查看结果）。
- **待领积分自动领取 & Edge 30 分钟浏览**
  - 支持 `/dashboard` 与 `/earn` 双数据源识别 Edge 30 分钟浏览卡片；采用两阶段执行策略：快速任务全部无头轻量完成，仅当 Edge 30 分钟浏览仍未满额时短暂切换为移出屏幕外且带 `WS_EX_NOACTIVATE` 防抢焦点的静音 `background_window` 挂满时长（已精简移除冗余且高失败率的视觉搜索模块）。
- **低资源占用与真正无感的后台定时**
  - 使用原生 `schtasks` 缓存查询（60s TTL）与纯 `psutil` 进程锁检测消除待机开销，配合自适应 UI 轮询（空闲 `4000ms` / 运行 `1200ms`）、DOM 签名对比及起始快照零浪费跳过已达标模块。
  - 驱动层启用 `CREATE_NO_WINDOW` 抑制黑框；设置定时后自动注册 **隐藏模式的 Windows 计划任务**（`MicrosoftRewards_DesktopAuto`），即使关闭主界面也能后台按时静默执行。

---

## 快速开始

### 方式一：直接下载桌面端 `.exe`（推荐）

1. 前往 [GitHub Releases](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest) 下载最新的 `MicrosoftRewardsDesktop.exe`。
2. 将 `MicrosoftRewardsDesktop.exe` 放在任意独立文件夹中双击运行（程序会在同级目录自动生成 `data/`、`profiles/`、`logs/`）。
3. 点击界面顶部 **「+ 新增账号」** 或 **「登录账号」**，在弹出的 Edge 窗口中登录你的微软账号，登录完成后关闭该浏览器窗口即可。
4. 点击 **「立即执行全部」** 测试运行，或在 **「定时与设置」** 中设定每日自动执行时间。

> **提示**：建议将常用账号设为默认开启；勾选后台无头模式并保存定时设置后，系统会自动创建隐藏的 Windows 定时任务，关掉软件主窗口也可按时静默跑完任务。

---

### 方式二：从源码运行与打包

#### 1. 环境准备
- Windows 10 / 11
- Microsoft Edge 浏览器（及与当前系统匹配的网络环境）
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

#### 3. 命令行模式（进阶 / 调试）

```bash
# 仅启动并最小化到系统托盘
python main.py --tray

# 静默无头执行一轮全部定时任务（供 Windows 任务计划程序调用）
python main.py --silent-run

# 环境与配置冒烟校验（输出 JSON 后退出）
python main.py --dry-check

# 对指定账号执行 CLI 实时状态检测
python main.py --cli-inspect default

# 对指定账号执行 CLI 全套任务（或通过 --modules 指定模块，逗号分隔）
python main.py --cli-run default
python main.py --cli-run default --modules daily_set,bing_search

# 打开 Edge 登录指定账号
python main.py --cli-login default
```

#### 4. 打包单文件 `.exe`

```bash
python build_exe.py
```

打包完成后将在 `dist/MicrosoftRewardsDesktop.exe` 生成独立单文件可执行程序。

---

## 目录结构

```text
Microsoft_rewards/
├── main.py                      # 桌面端 / 托盘 / 静默定时 / CLI 统一入口
├── build_exe.py                 # PyInstaller 单文件打包脚本
├── requirements.txt             # Python 依赖清单
├── app/
│   ├── config.py                # 应用配置、多账号引导与本地持久化
│   ├── logger.py                # 结构化日志与 UI 实时日志推送
│   ├── models.py                # 账号、任务状态与执行结果数据模型
│   ├── engine/
│   │   ├── browser.py           # 无黑框 Edge/Chrome WebDriver 管理与登录窗口启动
│   │   ├── inspector.py         # 积分、搜索上限、/earn 卡片与活动状态解析
│   │   ├── searcher.py          # 动态上限 Bing 搜索执行器
│   │   ├── daily_tasks.py       # Daily Set / Punchcard 任务与防卡死过滤
│   │   ├── solvers.py           # Quiz / 测验 / 互动任务自动解题器
│   │   ├── mobile_checkin.py    # OAuth2 与移动端 App DAPI 每日签到
│   │   ├── edge_browse.py       # Edge 浏览积分获取模块
│   │   ├── claimer.py           # 待领积分自动领取模块
│   │   └── orchestrator.py      # 全流程任务调度与单账号并发锁控制
│   ├── scheduler/
│   │   ├── daemon.py            # 应用内每日定时守卫线程
│   │   └── win_task.py          # Windows 隐藏计划任务自动注册与同步
│   └── ui/
│       ├── bridge.py            # pywebview 前后端 JS Bridge 接口
│       ├── tray.py              # 系统托盘图标与快捷菜单管理
│       ├── assets/icon.ico      # 应用图标
│       └── web/                 # Fluent UI 前端静态资源 (index.html / app.js / styles.css)
└── data/ & profiles/ & logs/    # 运行期本地产生（已纳入 .gitignore，不会提交至仓库）
```

---

## 换机迁移说明

如果需要把正在使用的桌面版迁移到另一台 Windows 电脑，请注意 **浏览器 Cookie 与应用配置的区别**：

1. **可以完整带走的部分**：
   - 将原目录的 `MicrosoftRewardsDesktop.exe` 与 `data/` 文件夹复制到新电脑同一目录下，即可保留**多账号列表、备注、定时设置与历史状态记录**。
   - 保留 `profiles/<账号ID>/mobile_oauth.json` 文件时，**移动端 App 签到的 OAuth Refresh Token 也能直接沿用**。
2. **无法跨电脑直接免登的部分（Edge Cookies）**：
   - 由于微软 Edge / Chromium 在 Windows 上会使用绑定本机硬件与当前 Windows 用户凭据的 **Windows DPAPI** 加密保存 `Cookies`，因此直接把 `profiles/` 复制到另一台电脑后，新电脑的 Edge **无法解密原电脑的浏览器登录态**（`logs/` 日志文件夹也无需复制）。
3. **换机后推荐步骤（仅需 2 步）**：
   - 复制 `MicrosoftRewardsDesktop.exe` 与 `data/`（可选保留 `profiles/<账号ID>/mobile_oauth.json`）到新电脑。
   - 在新电脑运行程序，对每个账号点一次 **「打开Edge登录」** 重新登录微软账号（完成后手动关掉 Edge），再到 **「定时与设置」** 点击一次保存以重新注册新电脑的 Windows 计划任务即可。

---

## 隐私与安全说明

- 所有个人账号信息（`data/app_config.json`）、每日状态快照（`data/status_*.json` / `data/snapshot_*.json`）、浏览器登录缓存（`edge_profile/`、`profiles/`）及运行日志（`logs/`）均仅保存在本地并已被 `.gitignore` 严格忽略。
- 程序不会将你的账号凭据或搜索记录上传至任何第三方服务器。

---

## 免责声明

本项目仅供学习 Windows 桌面开发、浏览器自动化与网络协议分析使用。请合理控制自动化执行频率并遵守 Microsoft 服务条款；因使用本工具导致的账号异常或积分变动风险需由使用者自行承担。
