# -*- coding: utf-8 -*-
"""
Windows Task Scheduler, Startup Registry Auto-Start, and Cache Cleaner utilities.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

from app.config import APP_DIR, load_config, resolve_profile_dir, update_config
from app.engine.browser import release_profile_locks
from app.logger import logger

WIN_TASK_NAME = "MicrosoftRewards_DesktopAuto"
RUN_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_VALUE = "MicrosoftRewardsDesktop"

_WIN_TASK_CACHE: Dict[str, Any] = {"value": None, "ts": 0.0}
_WIN_TASK_CACHE_TTL = 60.0


def _normalize_time(time_str: str) -> str:
    raw = (time_str or "08:30").strip().replace("：", ":").replace(".", ":")
    parts = raw.split(":")
    try:
        h = max(0, min(23, int(parts[0])))
        m = max(0, min(59, int(parts[1]))) if len(parts) > 1 and parts[1].isdigit() else 0
        return f"{h:02d}:{m:02d}"
    except Exception:
        return "08:30"


def _get_launch_command(flag: str, exe_override: Optional[str] = None) -> tuple[str, str]:
    if exe_override:
        return str(Path(exe_override).resolve()), flag
    if getattr(sys, "frozen", False):
        return str(Path(sys.executable).resolve()), flag
    py_dir = Path(sys.executable).resolve().parent
    pythonw = py_dir / "pythonw.exe"
    exe = str(pythonw if pythonw.exists() else sys.executable)
    main_py = str((APP_DIR / "main.py").resolve())
    return exe, f'"{main_py}" {flag}'


def is_windows_task_installed(force_refresh: bool = False) -> bool:
    if sys.platform != "win32":
        return False
    now = time.monotonic()
    if (
        not force_refresh
        and _WIN_TASK_CACHE["value"] is not None
        and (now - float(_WIN_TASK_CACHE["ts"])) < _WIN_TASK_CACHE_TTL
    ):
        return bool(_WIN_TASK_CACHE["value"])
    try:
        res = subprocess.run(
            ["schtasks", "/Query", "/TN", WIN_TASK_NAME],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=4,
            creationflags=0x08000000,
        )
        installed = res.returncode == 0
        _WIN_TASK_CACHE["value"] = installed
        _WIN_TASK_CACHE["ts"] = now
        return installed
    except Exception:
        return bool(_WIN_TASK_CACHE["value"]) if _WIN_TASK_CACHE["value"] is not None else False


def install_windows_task(time_str: str = "08:30", exe_override: Optional[str] = None) -> bool:
    if sys.platform != "win32":
        return False
    norm_time = _normalize_time(time_str)
    exe_path, arg_str = _get_launch_command("--silent-run", exe_override=exe_override)
    work_dir = str(Path(exe_path).resolve().parent if exe_override else APP_DIR.resolve())

    ps_script = f"""
    Unregister-ScheduledTask -TaskName 'MicrosoftRewards_DailyAuto' -Confirm:$false -ErrorAction SilentlyContinue
    $action = New-ScheduledTaskAction -Execute '{exe_path.replace("'", "''")}' -Argument '{arg_str.replace("'", "''")}' -WorkingDirectory '{work_dir.replace("'", "''")}'
    $t1 = New-ScheduledTaskTrigger -Daily -At '{norm_time}'
    $t1.Repetition = (New-ScheduledTaskTrigger -Once -At '{norm_time}' -RepetitionInterval (New-TimeSpan -Hours 1) -RepetitionDuration (New-TimeSpan -Days 1)).Repetition
    $t2 = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
    $settings = New-ScheduledTaskSettingsSet -Hidden -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Register-ScheduledTask -TaskName '{WIN_TASK_NAME}' -Action $action -Trigger @($t1, $t2) -Settings $settings -Force | Out-Null
    """
    res = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=12,
        creationflags=0x08000000,
    )
    if res.returncode == 0:
        _WIN_TASK_CACHE["value"] = True
        _WIN_TASK_CACHE["ts"] = time.monotonic()
        update_config({"schedule": {"win_task_installed": True, "time": norm_time}})
        logger.success(f"已注册隐藏后台 Windows 计划任务 ({norm_time} 起每小时无感自检 + 开机自启，不弹窗)", "scheduler")
        return True
    logger.error(f"注册 Windows 定时任务失败: {res.stderr.strip()}", "scheduler")
    return False


def uninstall_windows_task() -> bool:
    if sys.platform != "win32":
        return False
    subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command",
         f"Unregister-ScheduledTask -TaskName '{WIN_TASK_NAME}' -Confirm:$false -ErrorAction SilentlyContinue"],
        capture_output=True,
        creationflags=0x08000000,
    )
    _WIN_TASK_CACHE["value"] = False
    _WIN_TASK_CACHE["ts"] = time.monotonic()
    update_config({"schedule": {"win_task_installed": False}})
    logger.info("已卸载 Windows 定时任务。", "scheduler")
    return True


def is_startup_autostart() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, RUN_REG_VALUE)
            return bool(val)
    except Exception:
        return False


def set_startup_autostart(enabled: bool) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                exe_path, arg_str = _get_launch_command("--tray")
                cmd = f'"{exe_path}" {arg_str}'
                winreg.SetValueEx(key, RUN_REG_VALUE, 0, winreg.REG_SZ, cmd)
                logger.success("已开启开机自动启动至系统托盘。", "scheduler")
            else:
                try:
                    winreg.DeleteValue(key, RUN_REG_VALUE)
                except FileNotFoundError:
                    pass
                logger.info("已关闭开机自启。", "scheduler")
        update_config({"schedule": {"run_on_startup": enabled}})
        return True
    except Exception as e:
        logger.error(f"设置开机自启失败: {e}", "scheduler")
        return False


def clean_browser_caches() -> Dict[str, Any]:
    """Safely clean disposable browser caches across all configured profiles while preserving logins."""
    cfg = load_config()
    total_freed_mb = 0.0
    cleaned_profiles = 0

    for acc in cfg.get("accounts") or []:
        prof_dir = resolve_profile_dir(acc)
        if not prof_dir.exists():
            continue
        release_profile_locks(prof_dir)

        def dir_size(p: Path) -> int:
            s = 0
            try:
                for f in p.rglob("*"):
                    if f.is_file():
                        s += f.stat().st_size
            except Exception:
                pass
            return s

        before = dir_size(prof_dir)
        disposable = [
            prof_dir / "component_crx_cache",
            prof_dir / "GrShaderCache",
            prof_dir / "ShaderCache",
            prof_dir / "Crashpad",
            prof_dir / "BrowserMetrics",
            prof_dir / "Edge Wallet",
            prof_dir / "Edge Shopping",
            prof_dir / "Default" / "Cache",
            prof_dir / "Default" / "Code Cache",
            prof_dir / "Default" / "GPUCache",
            prof_dir / "Default" / "DawnGraphiteCache",
            prof_dir / "Default" / "DawnWebGPUCache",
            prof_dir / "Default" / "Service Worker" / "CacheStorage",
        ]
        for d in disposable:
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
        for pma in prof_dir.rglob("*.pma"):
            try:
                pma.unlink(missing_ok=True)
            except Exception:
                pass
        after = dir_size(prof_dir)
        total_freed_mb += max(0.0, (before - after) / (1024 * 1024))
        cleaned_profiles += 1

    logger.success(f"缓存清理完成：共清理 {cleaned_profiles} 个配置文件，释放 {total_freed_mb:.2f} MB。", "system")
    return {"profiles": cleaned_profiles, "freed_mb": round(total_freed_mb, 2)}
