# Microsoft Rewards 桌面助手 (MicrosoftAutoRewards)

[![Release](https://img.shields.io/github/v/release/GZ2z2z/MicrosoftAutoRewards?style=flat-square&logo=github)](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D4?style=flat-square&logo=windows)](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/github/license/GZ2z2z/MicrosoftAutoRewards?style=flat-square)](./LICENSE)

Windows 10 / 11 桌面与云服务器可用的 **Microsoft Rewards 自动化桌面助手**（单文件 `.exe`，当前版本 `v2.2.2`，开箱即用）。

---

## 核心特性

- **全程无头静默，不弹窗打扰**：所有任务状态获取固定走无头 Edge，默认全流程无窗口静默运行；最小化到托盘后自动停止前端轮询，闲置零额外占用。
- **全任务覆盖**：支持 **Daily Set（含新版 BingQA 测验 / 投票 / 拼图 / URL Offer / `/refer` 推荐卡）**、**`/earn` 日常与周期打卡**、**移动端零浏览器 DAPI 签到（支持跨区自动对齐）+ 阅读赚分**、**必应拟真桌面搜索（30 天去重 + 零增长冷却熔断）**、**Edge 30 分钟浏览**、**待领积分自动领取**。
- **每日限次防死循环**：每个账号每天最多自动运行 **2 次（首跑 1 次 + 最多补跑 1 次）**，仍未完成则当天不再自动补跑并在界面明确展示状态。
- **防风控与防冲突**：支持每日随机启动抖动、多账号同 IP 随机冷却间隔、GUI 启动保护（跳过未首跑账号，自动接管冷却到期补跑）、Windows 计划任务互斥防并发、秒级停止按钮。
- **彻底释放资源**：任务/检测结束后自动清理 `msedgedriver` 及该账号残留 `msedge` 子进程并回收内存；计划任务挂载 Windows Job Object，异常中断不留孤儿进程。
- **本地加密**：OAuth 凭据与会话 Cookie 通过 Windows DPAPI 本地加密保存，零第三方上报。

## 最新更新 (v2.2.2)

- **跨区移动签到自动对齐**：DAPI 与官网跨区（如 `US/CN`）且官网显示 `0/1` 时，沿用同一 `SAAndroid` 设备指纹定向补发 1 次对齐区域的 `type=103` 心跳，自动点亮官网 `1/1`；不再将未同步的 `0/1` 误报为已完成。
- **移动阅读防误报与重试修复**：过滤前一日残留 `30/30`，首篇返回 `p=0` 时不再误报完成或锁死当日后续重试。
- **消除双调度器死锁**：GUI 启动保护仅跳过未首跑账号，自动接管冷却到期的补跑任务，解决计划任务让位后卡在 `1/2 次` 不补跑的问题。
- **Daily Set URL Offer 加固**：切标签后显式等待页面就绪，外链加载超时 12 秒内 `window.stop()` 止损并恢复超时，避免卡死 45 秒漏打勾；新增 `v2.2.2` 版本标识（133 项单元测试全通过）。

---

## 快速开始

### 1. 直接使用 `.exe`（推荐）
1. 前往 [GitHub Releases](https://github.com/GZ2z2z/MicrosoftAutoRewards/releases/latest) 下载 `MicrosoftRewardsDesktop.exe`，放入独立目录双击运行。
2. 点击 **「+ 新增账号」** 或 **「打开 Edge 登录」** 登录微软账号，完成后手动关闭该 Edge 窗口。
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
