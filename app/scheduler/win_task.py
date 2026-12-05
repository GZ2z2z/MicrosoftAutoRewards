# -*- coding: utf-8 -*-
"""
Windows Task Scheduler, Startup Registry Auto-Start, and Cache Cleaner utilities.
Hardened with full system binary paths, UTF-16LE -EncodedCommand PowerShell invocation,
logon-collision avoidance, and anti-risk-control profile cache hygiene.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import app.config as app_config
import app.engine.orchestrator as orchestrator_mod
from app.config import APP_DIR, PROFILES_DIR, load_config, resolve_profile_dir, update_config
from app.engine.browser import is_profile_browser_running
from app.logger import logger

WIN_TASK_NAME = "MicrosoftRewards_DesktopAuto"
RUN_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_REG_VALUE = "MicrosoftRewardsDesktop"

_WIN_TASK_CACHE: Dict[str, Any] = {"value": None, "ts": 0.0}
_WIN_TASK_CACHE_TTL = 60.0

# Disposable browser caches ONLY — deliberately preserves cookies, logins,
# Edge Wallet, and Edge Shopping to avoid triggering anti-bot / risk-control flags.
_DISPOSABLE_CACHE_RELPATHS = (
    ("component_crx_cache",),
    ("GrShaderCache",),
    ("ShaderCache",),
    ("Crashpad",),
    ("BrowserMetrics",),
    ("Default", "Cache"),
    ("Default", "Code Cache"),
    ("Default", "GPUCache"),
    ("Default", "DawnGraphiteCache"),
    ("Default", "DawnWebGPUCache"),
    ("Default", "Service Worker", "CacheStorage"),
)


def _get_system_root() -> Path:
    return Path(os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows")


def _get_powershell_exe() -> str:
    return str(_get_system_root() / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def _get_schtasks_exe() -> str:
    return str(_get_system_root() / "System32" / "schtasks.exe")


def _encode_ps_command(script: str) -> str:
    """Encode a PowerShell script as UTF-16LE Base64 for -EncodedCommand."""
    return base64.b64encode(script.encode("utf-16le")).decode("ascii")


def _ps_single_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _normalize_time(time_str: str) -> str:
    raw = (time_str or "08:30").strip().replace("：", ":").replace(".", ":")
    parts = raw.split(":")
    try:
        h = max(0, min(23, int(parts[0])))
        m = max(0, min(59, int(parts[1]))) if len(parts) > 1 and parts[1].isdigit() else 0
        return f"{h:02d}:{m:02d}"
    except Exception:
        return "08:30"


def _get_retry_interval_min(sched_cfg: Optional[Dict[str, Any]] = None) -> int:
    try:
        raw = (sched_cfg or {}).get("retry_interval_min", 60)
        if raw is None or isinstance(raw, bool):
            return 60
        return max(10, min(1440, int(raw)))
    except Exception:
        return 60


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


def _is_subpath(child: Path, parent: Path) -> bool:
    try:
        child_res = child.resolve()
        parent_res = parent.resolve()
        return child_res == parent_res or parent_res in child_res.parents
    except Exception:
        return False


def _is_valid_profile_dir(prof_dir: Path) -> bool:
    """Ensure prof_dir is strictly contained within PROFILES_DIR or the legacy edge_profile directory."""
    try:
        resolved = prof_dir.resolve()
        app_dir = Path(getattr(app_config, "APP_DIR", APP_DIR)).resolve()
        profiles_dir = Path(getattr(app_config, "PROFILES_DIR", PROFILES_DIR)).resolve()
        legacy_dir = (app_dir / "edge_profile").resolve()
        if resolved == legacy_dir:
            return True
        if resolved != profiles_dir and profiles_dir in resolved.parents:
            return True
        return False
    except Exception:
        return False


def _is_login_sentinel_active(prof_dir: Path) -> bool:
    """Check cross-process .login_session.json sentinel (verifying PID + create_time via psutil)."""
    sentinel = prof_dir / ".login_session.json"
    if not sentinel.exists():
        return False
    try:
        data = json.loads(sentinel.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return False
        pid = data.get("pid")
        expected_ct = data.get("create_time")
        if not isinstance(pid, int) or pid <= 0:
            return False
        try:
            import psutil

            proc = psutil.Process(pid)
            if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                return False
            if expected_ct is not None:
                if abs(float(proc.create_time()) - float(expected_ct)) > 2.0:
                    return False
            return True
        except Exception:
            return False
    except Exception:
        return False


def _is_profile_logging_in(prof_dir: Path, account_id: Optional[str] = None) -> bool:
    """Check both in-process orchestrator login state and cross-process .login_session.json sentinel."""
    orch = getattr(orchestrator_mod, "orchestrator", None)
    if orch is not None and account_id:
        try:
            if orch.is_account_logging_in(account_id):
                return True
        except Exception:
            pass
    helper = getattr(orchestrator_mod, "is_profile_logging_in", None)
    if callable(helper):
        try:
            if helper(prof_dir):
                return True
        except Exception:
            pass
    return _is_login_sentinel_active(prof_dir)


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
            [_get_schtasks_exe(), "/Query", "/TN", WIN_TASK_NAME],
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


def install_windows_task_result(
    time_str: str = "08:30",
    exe_override: Optional[str] = None,
) -> Tuple[bool, str]:
    """Install/update Windows scheduled task and return (ok, message)."""
    if sys.platform != "win32":
        return False, "当前非 Windows 系统，不支持计划任务"

    cfg = load_config()
    sched = cfg.get("schedule") or {}
    norm_time = _normalize_time(time_str)
    retry_min = _get_retry_interval_min(sched)
    include_logon = not is_startup_autostart()

    exe_path, arg_str = _get_launch_command("--silent-run", exe_override=exe_override)
    work_dir = str(Path(exe_path).resolve().parent if exe_override else APP_DIR.resolve())

    if include_logon:
        logon_lines = (
            "$t2 = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME\n"
            "$triggers = @($t1, $t2)"
        )
        trigger_desc = f"{norm_time} 起每 {retry_min} 分钟无感自检 + 登录后自检"
    else:
        logon_lines = "$triggers = @($t1)"
        trigger_desc = f"{norm_time} 起每 {retry_min} 分钟无感自检（已开启托盘自启，避免登录冲突）"

    ps_script = (
        "$ErrorActionPreference = 'Stop'\n"
        "Unregister-ScheduledTask -TaskName 'MicrosoftRewards_DailyAuto' -Confirm:$false -ErrorAction SilentlyContinue\n"
        f"$action = New-ScheduledTaskAction -Execute {_ps_single_quote(exe_path)} "
        f"-Argument {_ps_single_quote(arg_str)} -WorkingDirectory {_ps_single_quote(work_dir)}\n"
        f"$t1 = New-ScheduledTaskTrigger -Daily -At {_ps_single_quote(norm_time)}\n"
        f"$t1.Repetition = (New-ScheduledTaskTrigger -Once -At {_ps_single_quote(norm_time)} "
        f"-RepetitionInterval (New-TimeSpan -Minutes {retry_min}) "
        f"-RepetitionDuration (New-TimeSpan -Hours 23 -Minutes 55)).Repetition\n"
        f"{logon_lines}\n"
        "$settings = New-ScheduledTaskSettingsSet -Hidden -StartWhenAvailable "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 4)\n"
        f"Register-ScheduledTask -TaskName {_ps_single_quote(WIN_TASK_NAME)} "
        "-Action $action -Trigger $triggers -Settings $settings -Force | Out-Null\n"
    )
    encoded = _encode_ps_command(ps_script)
    try:
        res = subprocess.run(
            [
                _get_powershell_exe(),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=0x08000000,
        )
    except Exception as e:
        msg = f"注册 Windows 定时任务异常: {e}"
        logger.error(msg, "scheduler")
        return False, msg

    if res.returncode == 0:
        _WIN_TASK_CACHE["value"] = True
        _WIN_TASK_CACHE["ts"] = time.monotonic()
        update_config({"schedule": {"win_task_installed": True, "time": norm_time}})
        msg = f"已注册隐藏后台 Windows 计划任务 ({trigger_desc})"
        logger.success(msg, "scheduler")
        return True, msg

    err = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
    msg = f"注册 Windows 定时任务失败: {err}"
    logger.error(msg, "scheduler")
    return False, msg


def install_windows_task(time_str: str = "08:30", exe_override: Optional[str] = None) -> bool:
    ok, _ = install_windows_task_result(time_str=time_str, exe_override=exe_override)
    return ok


def uninstall_windows_task_result() -> Tuple[bool, str]:
    """Uninstall Windows scheduled task and return (ok, message)."""
    if sys.platform != "win32":
        return False, "当前非 Windows 系统，不支持计划任务"

    ps_script = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$existing = Get-ScheduledTask -TaskName {_ps_single_quote(WIN_TASK_NAME)} -ErrorAction SilentlyContinue\n"
        "if ($null -ne $existing) {\n"
        f"    Unregister-ScheduledTask -TaskName {_ps_single_quote(WIN_TASK_NAME)} -Confirm:$false\n"
        "}\n"
    )
    encoded = _encode_ps_command(ps_script)
    try:
        res = subprocess.run(
            [
                _get_powershell_exe(),
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-EncodedCommand",
                encoded,
            ],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=0x08000000,
        )
    except Exception as e:
        msg = f"卸载 Windows 定时任务异常: {e}"
        logger.error(msg, "scheduler")
        return False, msg

    if res.returncode != 0:
        err = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
        msg = f"卸载 Windows 定时任务失败: {err}"
        logger.error(msg, "scheduler")
        return False, msg

    _WIN_TASK_CACHE["value"] = False
    _WIN_TASK_CACHE["ts"] = time.monotonic()
    update_config({"schedule": {"win_task_installed": False}})
    msg = "已卸载 Windows 定时任务。"
    logger.info(msg, "scheduler")
    return True, msg


def uninstall_windows_task() -> bool:
    ok, _ = uninstall_windows_task_result()
    return ok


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
        # Keep Windows Task Scheduler's -AtLogOn trigger synchronized with tray autostart
        try:
            if is_windows_task_installed(force_refresh=True):
                sched = (load_config().get("schedule") or {})
                install_windows_task_result(time_str=str(sched.get("time", "08:30")))
        except Exception as sync_err:
            logger.warn(f"同步 Windows 计划任务登录触发器失败: {sync_err}", "scheduler")
        return True
    except Exception as e:
        logger.error(f"设置开机自启失败: {e}", "scheduler")
        return False


def clean_browser_caches() -> Dict[str, Any]:
    """
    Safely clean disposable browser caches across configured profiles while preserving
    logins, cookies, Edge Wallet, and Edge Shopping.
    Skips any profile that is actively running, locked, logging in, or outside allowed dirs.
    """
    orch = getattr(orchestrator_mod, "orchestrator", None)
    if orch is not None and getattr(orch, "is_running", False):
        logger.warn("当前有自动化任务正在运行，已跳过缓存清理。", "system")
        return {"profiles": 0, "skipped": 0, "freed_mb": 0.0, "busy": True}

    ProfileLock = getattr(orchestrator_mod, "ProfileLock", None)
    cfg = load_config()
    total_freed_mb = 0.0
    cleaned_profiles = 0
    skipped_profiles = 0

    def dir_size(p: Path) -> int:
        s = 0
        try:
            for f in p.rglob("*"):
                if f.is_file() and not f.is_symlink():
                    s += f.stat().st_size
        except Exception:
            pass
        return s

    for acc in cfg.get("accounts") or []:
        if orch is not None and getattr(orch, "is_running", False):
            logger.warn("清理过程中检测到任务启动，停止继续清理其余配置目录。", "system")
            break

        acc_id = acc.get("id", "")
        prof_dir = resolve_profile_dir(acc)
        if not prof_dir.exists():
            continue

        if not _is_valid_profile_dir(prof_dir):
            logger.warn(f"跳过非法或越界的配置目录: {prof_dir}", "system")
            skipped_profiles += 1
            continue

        if _is_profile_logging_in(prof_dir, acc_id) or is_profile_browser_running(prof_dir):
            logger.info(f"账号【{acc.get('name') or acc_id}】浏览器正在运行或登录中，已跳过清理。", "system")
            skipped_profiles += 1
            continue

        p_lock = ProfileLock(prof_dir) if ProfileLock is not None else None
        if p_lock is not None and not p_lock.acquire():
            logger.info(f"账号【{acc.get('name') or acc_id}】配置目录正被占用，已跳过清理。", "system")
            skipped_profiles += 1
            continue

        try:
            # Re-verify after acquiring lock to avoid TOCTOU races
            if _is_profile_logging_in(prof_dir, acc_id) or is_profile_browser_running(prof_dir):
                skipped_profiles += 1
                continue

            before = dir_size(prof_dir)
            for rel_parts in _DISPOSABLE_CACHE_RELPATHS:
                target = prof_dir.joinpath(*rel_parts)
                if not target.exists() or target.is_symlink():
                    continue
                if not _is_subpath(target, prof_dir):
                    continue
                shutil.rmtree(target, ignore_errors=True)

            for pma in prof_dir.rglob("*.pma"):
                try:
                    if not pma.is_symlink() and _is_subpath(pma, prof_dir):
                        pma.unlink(missing_ok=True)
                except Exception:
                    pass

            after = dir_size(prof_dir)
            total_freed_mb += max(0.0, (before - after) / (1024 * 1024))
            cleaned_profiles += 1
        finally:
            if p_lock is not None:
                p_lock.release()

    skip_note = f"（跳过 {skipped_profiles} 个活动目录）" if skipped_profiles else ""
    logger.success(
        f"缓存清理完成：共清理 {cleaned_profiles} 个配置文件{skip_note}，释放 {total_freed_mb:.2f} MB。",
        "system",
    )
    return {
        "profiles": cleaned_profiles,
        "skipped": skipped_profiles,
        "freed_mb": round(total_freed_mb, 2),
    }
