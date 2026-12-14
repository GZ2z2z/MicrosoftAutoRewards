# -*- coding: utf-8 -*-
"""
Edge / Chrome WebDriver launcher with per-account isolated profile,
exact profile-process matching, clean stealth configuration, non-intrusive
on-screen background-window Z-order placement, and human-like interaction utilities.
"""

from __future__ import annotations

import ctypes
import gc
import hashlib
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

import psutil
from selenium import webdriver
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.edge.service import Service as EdgeService

from app.logger import logger

REALISTIC_WINDOW_SIZES: Tuple[Tuple[int, int], ...] = (
    (1280, 800),
    (1366, 768),
    (1440, 900),
    (1536, 864),
)


def get_profile_window_geometry(profile_dir: Path) -> Tuple[int, int, int, int]:
    """
    Deterministically derive a stable, realistic desktop window size and normal
    on-screen coordinates (x in 60..140, y in 40..100) from profile_dir.
    Avoids negative off-screen bot fingerprints while keeping per-profile stability.
    """
    key = _normalize_path_str(str(profile_dir.resolve()))
    digest = hashlib.sha256(key.encode("utf-8", errors="ignore")).digest()
    width, height = REALISTIC_WINDOW_SIZES[digest[0] % len(REALISTIC_WINDOW_SIZES)]
    pos_x = 60 + (digest[1] % 81)  # 60..140
    pos_y = 40 + (digest[2] % 61)  # 40..100
    return width, height, pos_x, pos_y


def detect_available_browser() -> str:
    if sys.platform == "win32":
        edge_paths = [
            os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), r"Microsoft\Edge\Application\msedge.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\Edge\Application\msedge.exe"),
        ]
        if any(os.path.exists(p) for p in edge_paths):
            return "edge"

        chrome_paths = [
            os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), r"Google\Chrome\Application\chrome.exe"),
            os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), r"Google\Chrome\Application\chrome.exe"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Google\Chrome\Application\chrome.exe"),
        ]
        if any(os.path.exists(p) for p in chrome_paths):
            return "chrome"
        return "edge"

    for edge_cmd in ["microsoft-edge", "microsoft-edge-stable", "msedge"]:
        if shutil.which(edge_cmd):
            return "edge"
    return "chrome"


def _normalize_path_str(raw: str) -> str:
    cleaned = (raw or "").strip().strip('"').strip("'")
    if not cleaned:
        return ""
    try:
        resolved = str(Path(cleaned).resolve())
    except Exception:
        resolved = os.path.abspath(cleaned)
    norm = os.path.normcase(os.path.normpath(resolved))
    # Strip trailing separator unless it's a drive root like c:\ or /
    if len(norm) > 3 and norm.endswith(os.sep):
        norm = norm.rstrip(os.sep)
    return norm


def _cmdline_matches_profile(cmdline: Optional[Iterable[str]], profile_dir: Path) -> bool:
    """
    Strictly parse browser command-line arguments and check exact equality of
    --user-data-dir against profile_dir. Prevents substring collisions such as
    profiles\\foo matching profiles\\foo_2.
    """
    if not cmdline:
        return False
    target = _normalize_path_str(str(profile_dir.resolve()))
    if not target:
        return False

    args = list(cmdline)
    i = 0
    n = len(args)
    while i < n:
        arg = (args[i] or "").strip().strip('"').strip("'")
        low = arg.lower()
        if low.startswith("--user-data-dir="):
            val = arg.split("=", 1)[1]
            if _normalize_path_str(val) == target:
                return True
        elif low == "--user-data-dir" and i + 1 < n:
            val = args[i + 1]
            if _normalize_path_str(val) == target:
                return True
            i += 1
        i += 1
    return False


def _matching_profile_procs(profile_dir: Path):
    """Yield live Edge/Chrome processes whose --user-data-dir exactly matches profile_dir."""
    target_names = {"msedge.exe", "chrome.exe", "msedge", "microsoft-edge", "chrome", "google-chrome"}
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name not in target_names:
                continue
            if _cmdline_matches_profile(proc.info.get("cmdline"), profile_dir):
                yield proc
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue


def is_profile_browser_running(profile_dir: Path) -> bool:
    """Return True if an Edge/Chrome process is currently running for profile_dir."""
    return any(True for _ in _matching_profile_procs(profile_dir))


def release_profile_locks(profile_dir: Path):
    """
    Only terminate orphaned automation processes whose --user-data-dir exactly
    matches this profile_dir (plus their recursive child processes such as
    crashpad-handler / renderers). Never touch other accounts or the user's normal Edge windows.
    """
    access_denied_warned = False

    def _warn_access_denied(exc: Exception) -> None:
        nonlocal access_denied_warned
        if not access_denied_warned:
            access_denied_warned = True
            logger.warn(f"清理浏览器配置残留进程时权限不足 (AccessDenied): {exc}", "browser")

    matched_roots = list(_matching_profile_procs(profile_dir))
    procs_by_pid = {}
    for proc in matched_roots:
        try:
            procs_by_pid[proc.pid] = proc
            for child in proc.children(recursive=True):
                try:
                    procs_by_pid[child.pid] = child
                except psutil.AccessDenied as exc:
                    _warn_access_denied(exc)
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    continue
        except psutil.AccessDenied as exc:
            _warn_access_denied(exc)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue

    procs = list(procs_by_pid.values())
    for proc in procs:
        try:
            proc.terminate()
        except psutil.AccessDenied as exc:
            _warn_access_denied(exc)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
    if procs:
        _, alive = psutil.wait_procs(procs, timeout=2.5)
        killed: List[psutil.Process] = []
        for proc in alive:
            try:
                proc.kill()
                killed.append(proc)
            except psutil.AccessDenied as exc:
                _warn_access_denied(exc)
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                pass
        if killed:
            try:
                psutil.wait_procs(killed, timeout=1.5)
            except psutil.AccessDenied as exc:
                _warn_access_denied(exc)
            except Exception:
                pass

    for lock_name in [
        "lockfile",
        "SingletonLock",
        "SingletonSocket",
        "SingletonCookie",
        "DevToolsActivePort",
    ]:
        lf = profile_dir / lock_name
        if lf.exists() or lf.is_symlink():
            try:
                lf.unlink(missing_ok=True)
            except Exception as exc:
                logger.warn(f"清理浏览器锁文件失败 ({lock_name}): {exc}", "browser")


def _cleanup_service_process(service) -> None:
    """Stop a WebDriver Service and reap its process + recursive children after launch failure."""
    if service is None:
        return

    tracked_procs: List[psutil.Process] = []
    try:
        svc_proc = getattr(service, "process", None)
        pid = getattr(svc_proc, "pid", None)
        if isinstance(pid, int) and pid > 0:
            parent = psutil.Process(pid)
            tracked_procs.append(parent)
            try:
                tracked_procs.extend(parent.children(recursive=True))
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        pass
    except Exception:
        pass

    stop_fn = getattr(service, "stop", None)
    if callable(stop_fn):
        try:
            stop_fn()
        except Exception:
            pass

    still_alive: List[psutil.Process] = []
    for proc in tracked_procs:
        try:
            if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                proc.terminate()
                still_alive.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    if still_alive:
        try:
            _, alive = psutil.wait_procs(still_alive, timeout=1.5)
            killed: List[psutil.Process] = []
            for proc in alive:
                try:
                    proc.kill()
                    killed.append(proc)
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    pass
            if killed:
                psutil.wait_procs(killed, timeout=1.5)
        except Exception:
            pass


def cleanup_driver_process(
    driver,
    quit_timeout: float = 2.5,
    skip_quit: bool = False,
) -> None:
    """
    Safely quit WebDriver (bounded by `quit_timeout` so a hung msedgedriver never
    blocks for Selenium's 120s HTTP read timeout) and ensure its msedgedriver/chromedriver
    service process and any leftover child processes do not leak.
    """
    if driver is None:
        return

    tracked_procs: List[psutil.Process] = []
    try:
        svc_proc = getattr(getattr(driver, "service", None), "process", None)
        if svc_proc and getattr(svc_proc, "pid", None):
            parent = psutil.Process(svc_proc.pid)
            tracked_procs.append(parent)
            try:
                tracked_procs.extend(parent.children(recursive=True))
            except Exception:
                pass
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        pass
    except Exception:
        pass

    if not skip_quit:
        timeout = max(0.0, float(quit_timeout))
        if timeout <= 0.0:
            try:
                driver.quit()
            except Exception:
                pass
        else:
            quit_done = threading.Event()

            def _do_quit():
                try:
                    driver.quit()
                except Exception:
                    pass
                finally:
                    quit_done.set()

            t = threading.Thread(target=_do_quit, name="DriverQuitCleanup", daemon=True)
            t.start()
            quit_done.wait(timeout=timeout)

    # Clean up any surviving driver service process (msedgedriver.exe / chromedriver.exe)
    still_alive: List[psutil.Process] = []
    for proc in tracked_procs:
        try:
            if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                proc.terminate()
                still_alive.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    if still_alive:
        try:
            _, alive = psutil.wait_procs(still_alive, timeout=1.5)
            for proc in alive:
                try:
                    proc.kill()
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                    pass
        except Exception:
            pass

    gc.collect()


def send_browser_to_background(driver, browser_name: str = "msedge"):
    """
    Push the non-headless Edge window behind other windows (HWND_BOTTOM + SWP_NOACTIVATE
    + WS_EX_NOACTIVATE) while keeping normal on-screen window coordinates and size so
    native Edge browsing telemetry stays active without off-screen bot fingerprints.
    """
    if sys.platform != "win32":
        return
    try:
        title = ""
        try:
            title = driver.title or ""
        except Exception:
            pass

        driver_pids = set()
        try:
            svc_proc = getattr(getattr(driver, "service", None), "process", None)
            if svc_proc and svc_proc.pid:
                parent = psutil.Process(svc_proc.pid)
                driver_pids = {p.pid for p in parent.children(recursive=True)}
                driver_pids.add(svc_proc.pid)
        except Exception:
            pass

        user32 = ctypes.windll.user32
        HWND_BOTTOM = 1
        GWL_EXSTYLE = -20
        WS_EX_NOACTIVATE = 0x08000000
        SWP_NOMOVE = 0x0002
        SWP_NOSIZE = 0x0001
        SWP_NOACTIVATE = 0x0010
        SWP_FRAMECHANGED = 0x0020

        matched = []

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def enum_cb(hwnd, lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            pid_val = ctypes.c_ulong(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
            if driver_pids and pid_val.value in driver_pids:
                matched.append(hwnd)
                return True
            if not driver_pids and title:
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    if title[:20] in buf.value:
                        matched.append(hwnd)
            return True

        user32.EnumWindows(enum_cb, 0)
        for hwnd in matched:
            try:
                ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_NOACTIVATE)
            except Exception:
                pass
            user32.SetWindowPos(
                hwnd,
                HWND_BOTTOM,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )
    except Exception:
        pass


def build_browser_options(
    profile_dir: Path,
    mode: str = "visible",
    is_chrome: bool = False,
):
    """
    Build clean desktop Edge/Chrome options free of server/bot container flags
    and UA/Client-Hints mismatches.
    NOTE: We intentionally do NOT disable msEdgeWallet/EdgeShopping/Sidebar/EntityExtraction
    so Microsoft Edge native 30-minute browsing telemetry stays intact.
    """
    opts = ChromeOptions() if is_chrome else EdgeOptions()
    width, height, pos_x, pos_y = get_profile_window_geometry(profile_dir)

    opts.add_argument(f"--user-data-dir={profile_dir.resolve()}")
    opts.add_argument(f"--window-size={width},{height}")
    opts.add_argument("--lang=zh-CN")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    opts.add_argument("--log-level=3")
    opts.add_argument("--disable-notifications")
    opts.add_argument("--no-first-run")
    opts.add_argument("--no-default-browser-check")
    opts.add_argument("--disk-cache-size=20971520")
    opts.add_argument("--media-cache-size=10485760")
    # Low-resource non-fingerprinting flags
    opts.add_argument("--mute-audio")
    opts.add_argument("--disable-sync")
    opts.add_argument("--disable-translate")
    opts.add_argument("--disable-default-apps")
    opts.add_argument("--js-flags=--max-old-space-size=256")

    if mode == "background_window":
        opts.add_argument(f"--window-position={pos_x},{pos_y}")
        opts.add_argument("--renderer-process-limit=2")
    elif mode == "headless":
        opts.add_argument("--headless=new")
        opts.add_argument("--disable-gpu")
        opts.add_argument("--renderer-process-limit=2")

    # Never spoof a mismatched Edge --user-agent onto Chrome fallback:
    # Chrome retains its own consistent native UA and Sec-CH-UA Client Hints.
    return opts


def create_driver(
    profile_dir: Path,
    mode: str = "visible",  # visible | background_window | headless
    engine: str = "edge",
    stop_event=None,
):
    """
    Launch Edge (preferred) or Chrome WebDriver with isolated profile directory.
    Rely cleanly on --disable-blink-features=AutomationControlled without detectable
    own-property JS overrides on navigator.webdriver or document.hidden.
    """
    if stop_event and stop_event.is_set():
        raise RuntimeError("浏览器启动已响应停止信号而取消")

    profile_dir.mkdir(parents=True, exist_ok=True)
    release_profile_locks(profile_dir)

    if stop_event and stop_event.is_set():
        raise RuntimeError("浏览器启动已响应停止信号而取消")

    chosen = (engine or "edge").lower()
    if chosen == "auto":
        chosen = detect_available_browser()

    def build_service(is_chrome: bool):
        svc = ChromeService() if is_chrome else EdgeService()
        if sys.platform == "win32":
            svc.creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return svc

    def _abort_if_stopped():
        if stop_event and stop_event.is_set():
            release_profile_locks(profile_dir)
            raise RuntimeError("浏览器启动已响应停止信号而取消")

    def _launch_webdriver(is_chrome: bool, launch_mode: str):
        service = build_service(is_chrome=is_chrome)
        options = build_browser_options(profile_dir, mode=launch_mode, is_chrome=is_chrome)
        try:
            if is_chrome:
                return webdriver.Chrome(options=options, service=service)
            return webdriver.Edge(options=options, service=service)
        except Exception:
            _cleanup_service_process(service)
            raise

    driver = None
    effective_mode = mode

    if chosen == "chrome":
        logger.info(f"正在启动 Google Chrome ({mode})...", "browser")
        try:
            driver = _launch_webdriver(is_chrome=True, launch_mode=mode)
        except Exception as chrome_err:
            _abort_if_stopped()
            if mode != "headless":
                logger.warn(f"Chrome 窗口模式启动失败 ({chrome_err})，回退至无头模式...", "browser")
                release_profile_locks(profile_dir)
                _abort_if_stopped()
                effective_mode = "headless"
                driver = _launch_webdriver(is_chrome=True, launch_mode="headless")
            else:
                release_profile_locks(profile_dir)
                raise
    else:
        try:
            logger.info(f"正在启动 Microsoft Edge ({mode})...", "browser")
            driver = _launch_webdriver(is_chrome=False, launch_mode=mode)
        except Exception as edge_err:
            _abort_if_stopped()
            if mode != "headless":
                logger.warn(f"Edge ({mode}) 创建窗口失败 ({edge_err})，尝试回退至 Edge 无头模式...", "browser")
                release_profile_locks(profile_dir)
                _abort_if_stopped()
                try:
                    effective_mode = "headless"
                    driver = _launch_webdriver(is_chrome=False, launch_mode="headless")
                except Exception as edge_hl_err:
                    _abort_if_stopped()
                    logger.warn(f"Edge 无头模式亦失败 ({edge_hl_err})，尝试回退至原生 Chrome...", "browser")
                    release_profile_locks(profile_dir)
                    _abort_if_stopped()
                    effective_mode = mode
                    driver = _launch_webdriver(is_chrome=True, launch_mode=mode)
            else:
                logger.warn(f"Edge 启动失败 ({edge_err})，尝试回退至原生 Chrome...", "browser")
                release_profile_locks(profile_dir)
                _abort_if_stopped()
                driver = _launch_webdriver(is_chrome=True, launch_mode=mode)

    try:
        driver._mar_mode = effective_mode
    except Exception:
        pass

    try:
        driver.set_page_load_timeout(45)
    except Exception:
        pass

    if effective_mode == "background_window":
        if not interruptible_sleep(0.15, stop_event):
            send_browser_to_background(driver)
        if not interruptible_sleep(0.35, stop_event):
            send_browser_to_background(driver)

    return driver


def interruptible_sleep(seconds: float, stop_event=None) -> bool:
    """
    Sleep up to `seconds`, waking immediately if `stop_event` is set.
    Returns True if interrupted by stop_event, False if full sleep completed.
    """
    secs = max(0.0, float(seconds))
    if stop_event is not None:
        if stop_event.is_set():
            return True
        return bool(stop_event.wait(secs))
    if secs > 0:
        time.sleep(secs)
    return False


def human_sleep(min_sec: float = 1.5, max_sec: float = 3.5, stop_event=None) -> bool:
    if max_sec < min_sec:
        min_sec, max_sec = max_sec, min_sec
    delay = random.uniform(max(0.0, min_sec), max(0.0, max_sec))
    return interruptible_sleep(delay, stop_event)


def native_click(
    driver,
    element,
    pause_range: Tuple[float, float] = (0.15, 0.45),
    js_fallback: bool = True,
    stop_event=None,
) -> bool:
    """
    Scroll an element naturally into view and perform a trusted Selenium click
    (ActionChains -> element.click()), using JS click only as explicit last-resort fallback.
    """
    if element is None or (stop_event and stop_event.is_set()):
        return False
    try:
        driver.execute_script(
            "arguments[0].scrollIntoView({behavior: 'smooth', block: 'center'});",
            element,
        )
    except Exception:
        if stop_event and stop_event.is_set():
            return False

    if human_sleep(pause_range[0], pause_range[1], stop_event):
        return False

    try:
        ActionChains(driver).move_to_element(element).pause(random.uniform(0.08, 0.25)).click().perform()
        return True
    except Exception:
        if stop_event and stop_event.is_set():
            return False

    try:
        element.click()
        return True
    except Exception:
        if stop_event and stop_event.is_set():
            return False

    if js_fallback and not (stop_event and stop_event.is_set()):
        try:
            driver.execute_script("arguments[0].click();", element)
            return True
        except Exception:
            pass
    return False


def simulate_scroll(driver, steps: Optional[int] = None, stop_event=None):
    """
    Simulate natural human reading scroll with varied step counts, distances,
    occasional slight upward re-read scrolls, and randomized pauses.
    """
    if stop_event and stop_event.is_set():
        return
    try:
        metrics = driver.execute_script(
            "return {h: Math.max(document.body.scrollHeight || 0, document.documentElement.scrollHeight || 1200, 900), "
            "vh: window.innerHeight || 760, y: window.scrollY || 0};"
        ) or {"h": 1400, "vh": 760, "y": 0}
        total_height = int(metrics.get("h") or 1400)
        viewport_h = max(360, int(metrics.get("vh") or 760))
        current = int(metrics.get("y") or 0)
        max_y = max(200, total_height - viewport_h)

        actual_steps = random.randint(2, 5) if steps is None else max(1, int(steps) + random.choice([-1, 0, 0, 1]))
        for idx in range(actual_steps):
            if stop_event and stop_event.is_set():
                return
            # Natural downward step proportional to viewport with jitter
            delta = int(viewport_h * random.uniform(0.32, 0.78))
            # Occasional small upward scroll mid-read like a real user glancing back
            if idx > 0 and current > 280 and random.random() < 0.22:
                current = max(0, current - random.randint(90, 260))
            else:
                current = min(max_y, current + delta)
            driver.execute_script("window.scrollTo({top: arguments[0], behavior: 'smooth'});", current)
            if human_sleep(0.55, 1.65, stop_event):
                return

        # Occasionally scroll partially back up (non-deterministic position & pause)
        if not (stop_event and stop_event.is_set()) and current > 300 and random.random() < 0.45:
            back_y = random.randint(0, max(60, min(current - 80, int(viewport_h * 0.6))))
            driver.execute_script("window.scrollTo({top: arguments[0], behavior: 'smooth'});", back_y)
            human_sleep(0.45, 1.25, stop_event)
    except Exception:
        pass


def wait_for_document_ready(driver, timeout: float = 15.0, stop_event=None) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if stop_event and stop_event.is_set():
            return False
        try:
            state = driver.execute_script("return document.readyState;")
            if state in ("interactive", "complete"):
                return True
        except Exception:
            if stop_event and stop_event.is_set():
                return False
        if interruptible_sleep(0.3, stop_event):
            return False
    return False
