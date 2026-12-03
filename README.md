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
  - 最小化后自动常驻 Windows 系统托盘，支持从托盘菜单直接一键执行或呼出主窗口。
- **多账号隔离与可视化登录引导**
  - 顶部内置 **「+ 新增账号」** 与 **「登录账号」** 按钮，一键打开该账号专属的独立 Edge Profile 窗口完成微软账号登录，各账号 Cookie、配置与积分状态完全隔离（`profiles/`）。
- **动态上限 Bing 搜索**
  - 自动探测账户实时搜索积分上限（如 `15` / `60` / `90` 分）与当前缺口，仅按剩余所需次数执行搜索，完成即止，避免无效请求与风控风险。
- **移动端 App 每日签到（Mobile Check-In）**
  - 集成微软 OAuth2 授权与移动端 DAPI 打卡接口（`Gamification_Sapphire_DailyCheckIn` / App Daily Check-In），支持多账号独立移动端凭据持久化。
- **`/earn` 任务智能识别与防卡死过滤**
  - 自动处理 Daily Set 每日任务集、常规活动卡片及多阶段 Punchcard，自动过滤纯推广横幅卡片。
  - 智能识别并跳过不可自动化的子任务（如“条款和条件”“设定奖励目标”“搜索 7 天”“立即安装”），避免流程卡死；内置 Quiz 问答与点击类任务自动求解器。
- **待领积分自动领取 & Edge 浏览任务**
  - 自动扫描并领取当前账户中所有可执行的一键领取（Auto-Claim）活动积分，并支持 Edge 浏览时长积分获取（已精简移除冗余且高失败率的视觉搜索模块）。
- **真正无感的后台定时执行**
  - 驱动层启用 `CREATE_NO_WINDOW` 抑制控制台黑框，支持 `headless` 无头执行。
  - 在设置中开启定时任务后，程序会自动同步注册 **隐藏模式的 Windows 计划任务**（`MicrosoftRewards_DesktopAuto`），即使完全关闭主界面也能在后台按时静默运行且不弹出浏览器或黑框。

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

# 对指定账号执行 CLI 检测或流水线（mode: inspect | run）
python main.py --cli-test --account default --mode inspect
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

## 隐私与安全说明

- 所有个人账号信息（`data/app_config.json`）、每日状态快照（`data/status_*.json` / `data/snapshot_*.json`）、浏览器登录缓存（`edge_profile/`、`profiles/`）及运行日志（`logs/`）均仅保存在本地并已被 `.gitignore` 严格忽略。
- 程序不会将你的账号凭据或搜索记录上传至任何第三方服务器。

---

## 免责声明

本项目仅供学习 Windows 桌面开发、浏览器自动化与网络协议分析使用。请合理控制自动化执行频率并遵守 Microsoft 服务条款；因使用本工具导致的账号异常或积分变动风险需由使用者自行承担。
