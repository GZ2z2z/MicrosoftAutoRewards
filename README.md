# Microsoft Rewards 桌面助手 (MicrosoftAutoRewards)

[![Release](https://img.shields.io/github/v/release/GZ2z2z/MicrosoftAutoRewards?style=flat-square&logo=github)](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4?style=flat-square&logo=windows)](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/github/license/GZ2z2z/MicrosoftAutoRewards?style=flat-square)](./LICENSE)

Windows 10 / 11 桌面与云服务器可用的 **Microsoft Rewards 自动化桌面助手**（单文件 `.exe`，当前版本 `v2.2.4`，开箱即用）。

---

## 核心特性

- **全程无头静默，不弹窗打扰**：所有任务状态获取固定走无头 Edge，默认全流程无窗口静默运行；最小化到托盘后自动停止前端轮询，闲置零额外占用。
- **全任务覆盖**：支持 **Daily Set（含新版 BingQA 测验 / 投票 / 拼图 / URL Offer / `/refer` 推荐卡）**、**`/earn` 日常与周期打卡**、**移动端零浏览器 DAPI 签到（支持跨区自动对齐）+ 阅读赚分**、**必应拟真桌面搜索（30 天去重 + 零增长冷却熔断）**、**Edge 30 分钟浏览**、**待领积分自动领取**。
- **每日限次防死循环**：每个账号每天最多自动运行 **2 次（首跑 1 次 + 最多补跑 1 次）**，仍未完成则当天不再自动补跑并在界面明确展示状态。
- **防风控与防冲突**：支持每日随机启动抖动、多账号同 IP 随机冷却间隔、GUI 启动保护（跳过未首跑账号，自动接管冷却到期补跑）、Windows 计划任务互斥防并发、秒级停止按钮。
- **彻底释放资源**：任务/检测结束后自动清理 `msedgedriver`、残留 `msedge` 子进程树及 `DevToolsActivePort` 锁文件；后台计划任务与 CLI 入口均挂载 Windows Job Object，异常中断不留孤儿进程。
- **本地加密**：OAuth 凭据与会话 Cookie 通过 Windows DPAPI 本地加密保存，零第三方上报。

## 最新更新 (v2.2.4)

- **抗虚拟网卡 / Tailscale DNS 超时**：`curl_cffi` 启用 IPv4 预解析与 6 秒连接超时，遇到 `curl: (28)` 等传输超时自动透明回退系统原生 DNS 会话并触发进程级粘性熔断，彻底解决 OAuth / `getuserinfo` 反复超时与告警刷屏。
- **Edge 30 分钟浏览诊断与修复**：新增 Edge 浏览器级 Profile 登录态检测（兼容 `Default` / `Profile 1` 等多子目录），明确提示在 `edge://settings/profiles` 绑定微软账号以激活浏览计时；修复无头模式下停滞重激活信标的死代码。
- **后台进程回收 3 处加固**：`--cli-run` / `--cli-inspect` 补充挂载 Windows Job Object；驱动构造失败立即回收已拉起的 `msedgedriver`；`release_profile_locks` 补充清理 `DevToolsActivePort` 并等待进程句柄释放（152 项单元测试全通过）。

---

## 快速开始

### 1. 直接使用 `.exe`（推荐）
1. 前往 [GitHub Releases](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest) 下载 `MicrosoftRewardsDesktop.exe`，放入独立目录双击运行。
2. 点击 **「+ 新增账号」** 或 **「打开 Edge 登录」**，在 `edge://settings/profiles` 绑定 Edge 浏览器配置文件并在 `rewards.bing.com` 完成微软账号登录（确保 Edge 30 分钟浏览计时生效），随后手动关闭该 Edge 窗口。
3. 点击 **「实时检测状态」** 确认状态，点击 **「立即执行全部」** 或在 **「定时与设置」** 开启 Windows 后台计划任务即可。
4. **旧版升级**：直接替换 `.exe`（保留 `data/` 与 `profiles/`）；若旧配置仍为后台窗口模式，可在设置页切为 **无窗口静默模式** 并保存。

### 2. 源码运行与打包（Python 3.10+）
```bash
pip install -r requirements.txt
python main.py                              # 启动桌面端
python -m unittest discover -s tests -v     # 运行单元测试
python build_exe.py                         # 打包 dist/MicrosoftRewardsDesktop.exe
```

常用命令行参数（`.exe` 同样支持）：
```bash
MicrosoftRewardsDesktop.exe --tray                          # 启动并最小化到托盘
MicrosoftRewardsDesktop.exe --silent-run                    # 执行一次定时自检（计划任务调用）
MicrosoftRewardsDesktop.exe --silent-run --force            # 强制执行（忽略今日完成/上限）
MicrosoftRewardsDesktop.exe --dry-check                     # 配置与环境冒烟检查
MicrosoftRewardsDesktop.exe --cli-inspect <account_id>      # 无头检测指定账号状态
MicrosoftRewardsDesktop.exe --cli-run <account_id> --modules daily_set,auto_claim
```

---

## 换机与免责说明

- **换机迁移**：复制 `.exe` 与 `data/` 到新机即可保留账号列表与设置；因 Edge 配置与 DPAPI 加密绑定当前 Windows 用户，换机后需对每个账号重新点击一次 **「打开 Edge 登录」** 并保存计划任务。
- **免责声明**：本项目仅用于桌面自动化与协议学习，请合理控制频率并遵守 Microsoft 服务条款，相关账号风险由使用者自行承担。
