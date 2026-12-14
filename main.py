# -*- coding: utf-8 -*-
"""
Main desktop & CLI entrypoint for Microsoft Rewards Desktop.
Supports:
  - Normal GUI mode (pywebview + system tray + in-app daily scheduler)
  - --tray: Start minimized to system tray with scheduler active
  - --silent-run: Run scheduled cycle headlessly without GUI (for Windows Task Scheduler)
  - --force: Force execution (ignore today's completed status or disabled schedule)
  - --dry-check: Verify environment & config and exit 0 (smoke check)
  - --cli-inspect <account_id>: Inspect live account status from CLI (respects config)
  - --cli-run <account_id>: Run automation pipeline from CLI (optional --modules)
  - --cli-login <account_id>: Open detached Edge login window for a specified account
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path

if sys.platform == "win32":
    try:
        if sys.stdout:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if sys.stderr:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from app.config import APP_VERSION, BUNDLE_DIR, load_config
from app.engine.orchestrator import orchestrator
from app.logger import logger
from app.scheduler.daemon import run_scheduled_cycle, scheduler_daemon
from app.ui.bridge import DesktopBridge
from app.ui.tray import TrayManager, ensure_icon_files


_GUI_MUTEX_NAME = "MicrosoftRewardsDesktopAppMutex"
_SILENT_JOB_HANDLE = None


def _is_gui_already_running() -> bool:
    """Probe whether the desktop GUI instance holds the single-instance Win32 mutex."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        SYNCHRONIZE = 0x00100000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenMutexW(SYNCHRONIZE, False, _GUI_MUTEX_NAME)
        if handle:
            try:
                kernel32.CloseHandle(handle)
            except Exception:
                pass
            return True
        return False
    except Exception:
        return False


def _assign_kill_on_close_job():
    """
    Assign the current process to a Windows Job Object with JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    so child Edge/WebDriver processes are automatically reaped if Task Scheduler hard-kills --silent-run.
    """
    global _SILENT_JOB_HANDLE
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("ReadOperationCount", ctypes.c_uint64),
                ("WriteOperationCount", ctypes.c_uint64),
                ("OtherOperationCount", ctypes.c_uint64),
                ("ReadTransferCount", ctypes.c_uint64),
                ("WriteTransferCount", ctypes.c_uint64),
                ("OtherTransferCount", ctypes.c_uint64),
            ]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
        JobObjectExtendedLimitInformation = 9

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.GetCurrentProcess.argtypes = []
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None

        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok_set = kernel32.SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok_set:
            kernel32.CloseHandle(job)
            return None

        ok_assign = kernel32.AssignProcessToJobObject(job, kernel32.GetCurrentProcess())
        if not ok_assign:
            kernel32.CloseHandle(job)
            return None

        _SILENT_JOB_HANDLE = job
        return job
    except Exception:
        return None


def _acquire_gui_mutex():
    """Ensure only one desktop GUI instance runs at a time on Windows."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        mutex = kernel32.CreateMutexW(None, False, _GUI_MUTEX_NAME)
        last_err = ctypes.get_last_error()
        ERROR_ALREADY_EXISTS = 183
        if last_err == ERROR_ALREADY_EXISTS:
            if mutex:
                try:
                    kernel32.CloseHandle(mutex)
                except Exception:
                    pass
            ctypes.windll.user32.MessageBoxW(
                0,
                "Microsoft Rewards 桌面助手已在运行中，请查看屏幕右下角系统托盘图标。",
                "Microsoft Rewards 桌面助手",
                0x40,
            )
            return False
        return mutex
    except Exception:
        return None


def _release_gui_mutex(mutex_handle) -> None:
    """Close Win32 GUI mutex handle cleanly on exit."""
    if sys.platform != "win32" or not mutex_handle:
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(mutex_handle)
    except Exception:
        pass


def _shutdown_orchestrator(timeout: float = 8.0) -> None:
    """Gracefully shut down orchestrator, falling back to request_stop if shutdown() is unavailable."""
    shutdown_fn = getattr(orchestrator, "shutdown", None)
    if callable(shutdown_fn):
        try:
            shutdown_fn(timeout=timeout)
            return
        except Exception as e:
            logger.warn(f"编排器优雅退出异常: {e}", "system")
    try:
        orchestrator.request_stop()
    except Exception:
        pass


def launch_desktop_app(start_minimized: bool = False):
    import webview

    gui_mutex = _acquire_gui_mutex()
    if gui_mutex is False:
        return

    quitting = threading.Event()
    shutdown_lock = threading.Lock()
    shutdown_done = {"flag": False}
    tray: TrayManager | None = None

    def graceful_shutdown():
        with shutdown_lock:
            if shutdown_done["flag"]:
                return
            shutdown_done["flag"] = True
        quitting.set()
        # Signal orchestrator stop FIRST so scheduler_daemon.stop() never blocks 2s waiting on run_pipeline
        try:
            orchestrator.request_stop()
        except Exception:
            pass
        try:
            scheduler_daemon.cancel_active_cycle()
            scheduler_daemon.stop()
        except Exception:
            pass
        _shutdown_orchestrator(timeout=8.0)
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        try:
            logger.close()
        except Exception:
            pass

    try:
        load_config()
        logger.info(f"Microsoft Rewards 桌面助手 v{APP_VERSION} 启动...", "system")
        ensure_icon_files()
        web_entry = BUNDLE_DIR / "app" / "ui" / "web" / "index.html"
        if not web_entry.exists():
            web_entry = Path(__file__).resolve().parent / "app" / "ui" / "web" / "index.html"

        bridge = DesktopBridge()

        window = webview.create_window(
            title="Microsoft Rewards 桌面助手",
            url=web_entry.as_uri(),
            js_api=bridge,
            width=1200,
            height=780,
            min_size=(960, 640),
            hidden=start_minimized,
        )
        bridge.set_window(window)
        set_ui_visible = getattr(bridge, "set_ui_visible", lambda _v: None)

        def show_window():
            try:
                window.show()
                window.restore()
            except Exception:
                pass
            try:
                set_ui_visible(True)
            except Exception:
                pass

        def run_all_from_tray():
            if not orchestrator.is_running:
                acc_id = load_config().get("active_account_id")
                threading.Thread(
                    target=orchestrator.run_pipeline,
                    kwargs={"account_id": acc_id, "modules": None, "silent": False},
                    daemon=True,
                ).start()

        def quit_app():
            quitting.set()
            try:
                orchestrator.request_stop()
            except Exception:
                pass
            try:
                scheduler_daemon.cancel_active_cycle()
                scheduler_daemon.stop()
            except Exception:
                pass
            try:
                window.destroy()
            except Exception:
                pass

        tray = TrayManager(on_show=show_window, on_run_all=run_all_from_tray, on_quit=quit_app)

        def on_closing():
            if not quitting.is_set():
                cfg = load_config()
                if (cfg.get("ui") or {}).get("minimize_to_tray", True):
                    try:
                        set_ui_visible(False)
                    except Exception:
                        pass
                    try:
                        window.hide()
                    except Exception:
                        pass
                    return False  # Cancel close -> minimize to tray
            quitting.set()
            try:
                orchestrator.request_stop()
            except Exception:
                pass
            try:
                scheduler_daemon.cancel_active_cycle()
                scheduler_daemon.stop()
            except Exception:
                pass
            if tray is not None:
                try:
                    tray.stop()
                except Exception:
                    pass
            return True

        window.events.closing += on_closing

        def on_started():
            try:
                set_ui_visible(not start_minimized)
            except Exception:
                pass
            if tray is not None:
                tray.start()
            scheduler_daemon.start()
            logger.info(f"Microsoft Rewards 桌面助手 v{APP_VERSION} 已就绪。", "system")

        webview.start(on_started, debug=False)
    finally:
        graceful_shutdown()
        _release_gui_mutex(gui_mutex)


def main():
    parser = argparse.ArgumentParser(description="Microsoft Rewards 桌面助手")
    parser.add_argument("--tray", action="store_true", help="启动时最小化到系统托盘")
    parser.add_argument("--silent-run", action="store_true", help="后台静默执行一次定时自检打卡")
    parser.add_argument("--force", action="store_true", help="强制执行（忽略今日已完成标记）")
    parser.add_argument("--dry-check", action="store_true", help="验证配置与运行环境并退出")
    parser.add_argument("--cli-inspect", type=str, default=None, help="CLI 实时检测指定账号状态")
    parser.add_argument("--cli-run", type=str, default=None, help="CLI 执行指定账号全套任务")
    parser.add_argument("--cli-login", type=str, default=None, help="CLI 打开 Edge 登录指定账号")
    parser.add_argument("--modules", type=str, default=None, help="逗号分隔模块名: daily_set,earn_tasks,mobile_checkin,edge_browse,bing_search,auto_claim")
    args = parser.parse_args()

    if args.dry_check:
        cfg = load_config()
        ensure_icon_files()
        print(
            json.dumps(
                {
                    "ok": True,
                    "version": APP_VERSION,
                    "accounts": len(cfg.get("accounts") or []),
                    "active": cfg.get("active_account_id"),
                },
                ensure_ascii=False,
            )
        )
        return

    if args.silent_run:
        logger.info(f"Microsoft Rewards 桌面助手 v{APP_VERSION} 后台静默调度启动...", "scheduler")
        if not args.force and _is_gui_already_running():
            logger.info("检测到桌面主程序已在运行，后台计划任务自动让位给内置调度器。", "scheduler")
            logger.close()
            sys.exit(0)
        _assign_kill_on_close_job()
        try:
            code = run_scheduled_cycle(force=args.force)
        finally:
            _shutdown_orchestrator(timeout=5.0)
            logger.close()
        sys.exit(code)

    if args.cli_login:
        try:
            ok = orchestrator.login_account(args.cli_login)
        finally:
            logger.close()
        sys.exit(0 if ok else 1)

    if args.cli_inspect:
        _assign_kill_on_close_job()
        try:
            snap = orchestrator.inspect_account(args.cli_inspect, headless=None)
            print(json.dumps(snap, ensure_ascii=False, indent=2))
        finally:
            _shutdown_orchestrator(timeout=5.0)
            logger.close()
        sys.exit(0 if snap else 1)

    if args.cli_run:
        _assign_kill_on_close_job()
        mods = [m.strip() for m in args.modules.split(",") if m.strip()] if args.modules else None
        try:
            snap = orchestrator.run_pipeline(account_id=args.cli_run, modules=mods, silent=False)
            print(json.dumps(snap, ensure_ascii=False, indent=2))
        finally:
            _shutdown_orchestrator(timeout=5.0)
            logger.close()
        sys.exit(0 if snap else 1)

    launch_desktop_app(start_minimized=args.tray)


if __name__ == "__main__":
    main()
