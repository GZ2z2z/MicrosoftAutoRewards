# -*- coding: utf-8 -*-
"""
Edge / Chrome WebDriver launcher with per-account isolated profile,
safe lock cleanup, background-window placement (preserving native Edge telemetry),
and human-like interaction utilities.
"""

from __future__ import annotations

import ctypes
import os
import random
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import psutil
from selenium import webdriver
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.edge.service import Service as EdgeService

from app.logger import logger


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


def _matching_profile_procs(profile_dir: Path):
    """Yield live Edge/Chrome processes whose cmdline explicitly points to profile_dir."""
    resolved = str(profile_dir.resolve()).lower()
    target_names = {"msedge.exe", "chrome.exe", "msedge", "microsoft-edge", "chrome", "google-chrome"}
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if name not in target_names:
                continue
            cmdline = " ".join(proc.info.get("cmdline") or []).lower()
            if resolved and resolved in cmdline:
                yield proc
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue


def is_profile_browser_running(profile_dir: Path) -> bool:
    """Return True if an Edge/Chrome process is currently running for profile_dir."""
    return any(True for _ in _matching_profile_procs(profile_dir))


def release_profile_locks(profile_dir: Path):
    """
    Only terminate orphaned automation processes whose command line explicitly
    references this exact profile_dir. Never touch the user's normal Edge windows.
    """
    procs = list(_matching_profile_procs(profile_dir))
    for proc in procs:
        try:
            proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
    if procs:
        _, alive = psutil.wait_procs(procs, timeout=2.5)
        for proc in alive:
            try:
                proc.kill()
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                pass

    for lock_name in ["lockfile", "SingletonLock", "SingletonSocket", "SingletonCookie"]:
        lf = profile_dir / lock_name
        if lf.exists():
            try:
                lf.unlink(missing_ok=True)
            except Exception:
                pass


def send_browser_to_background(driver, browser_name: str = "msedge"):
    """
    Push the non-headless Edge window off-screen and behind other windows with WS_EX_NOACTIVATE
    so it never pops up or steals focus while keeping native Edge 30-min telemetry active.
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
                matched.append((hwnd, True))
                return True
            if not driver_pids and title:
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    if title[:20] in buf.value:
                        matched.append((hwnd, False))
            return True

        user32.EnumWindows(enum_cb, 0)
        for hwnd, exact_pid in matched:
            try:
                ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex_style | WS_EX_NOACTIVATE)
            except Exception:
                pass
            if exact_pid:
                user32.SetWindowPos(
                    hwnd, HWND_BOTTOM, -2400, -2400, 0, 0,
                    SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                )
            else:
                user32.SetWindowPos(
                    hwnd, HWND_BOTTOM, 0, 0, 0, 0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                )
    except Exception:
        pass


def create_driver(
    profile_dir: Path,
    mode: str = "visible",  # visible | background_window | headless
    engine: str = "edge",
):
    """
    Launch Edge or Chrome WebDriver with isolated profile directory.
    NOTE: We intentionally do NOT disable msEdgeWallet/EdgeShopping/Sidebar/EntityExtraction
    so Microsoft Edge native 30-minute browsing telemetry stays intact.
    """
    profile_dir.mkdir(parents=True, exist_ok=True)
    release_profile_locks(profile_dir)

    chosen = engine.lower()
    if chosen == "auto":
        chosen = detect_available_browser()

    def build_opts(is_chrome: bool):
        opts = ChromeOptions() if is_chrome else EdgeOptions()
        opts.add_argument(f"--user-data-dir={profile_dir.resolve()}")
        opts.add_argument("--window-size=1024,720" if mode == "background_window" else "--window-size=1320,880")
        opts.add_argument("--lang=zh-CN")
        opts.add_argument("--no-sandbox")
        opts.add_argument("--disable-dev-shm-usage")
        opts.add_argument("--disable-blink-features=AutomationControlled")
        opts.add_experimental_option("excludeSwitches", ["enable-automation"])
        opts.add_experimental_option("useAutomationExtension", False)
        opts.add_argument("--log-level=3")
        opts.add_argument("--disable-notifications")
        opts.add_argument("--disable-popup-blocking")
        opts.add_argument("--no-first-run")
        opts.add_argument("--no-default-browser-check")
        opts.add_argument("--disk-cache-size=20971520")
        opts.add_argument("--media-cache-size=10485760")
        # Low-resource flags
        opts.add_argument("--mute-audio")
        opts.add_argument("--disable-sync")
        opts.add_argument("--disable-translate")
        opts.add_argument("--disable-default-apps")
        opts.add_argument("--js-flags=--max-old-space-size=256")

        if mode == "background_window":
            opts.add_argument("--window-position=-2400,-2400")
            opts.add_argument("--renderer-process-limit=2")
        elif mode == "headless":
            opts.add_argument("--headless=new")
            opts.add_argument("--disable-gpu")
            opts.add_argument("--disable-extensions")
            opts.add_argument("--disable-component-extensions-with-background-pages")
            opts.add_argument("--renderer-process-limit=2")

        if is_chrome:
            opts.add_argument(
                "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36 Edg/133.0.0.0"
            )
        return opts

    def build_service(is_chrome: bool):
        svc = ChromeService() if is_chrome else EdgeService()
        if sys.platform == "win32":
            svc.creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        return svc

    driver = None
    if chosen == "chrome":
        logger.info("正在启动 Google Chrome 浏览器驱动...", "browser")
        driver = webdriver.Chrome(options=build_opts(is_chrome=True), service=build_service(is_chrome=True))
    else:
        try:
            logger.info(f"正在启动 Microsoft Edge ({mode})...", "browser")
            driver = webdriver.Edge(options=build_opts(is_chrome=False), service=build_service(is_chrome=False))
        except Exception as edge_err:
            logger.warn(f"Edge 启动失败 ({edge_err})，尝试切换 Chrome...", "browser")
            driver = webdriver.Chrome(options=build_opts(is_chrome=True), service=build_service(is_chrome=True))

    try:
        driver.set_page_load_timeout(45)
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {
                "source": """
                Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                Object.defineProperty(document, 'hidden', { get: () => false });
                Object.defineProperty(document, 'visibilityState', { get: () => 'visible' });
                """
            },
        )
    except Exception:
        pass

    if mode == "background_window":
        time.sleep(0.8)
        send_browser_to_background(driver)

    return driver


def human_sleep(min_sec: float = 1.5, max_sec: float = 3.5, stop_event=None):
    delay = random.uniform(min_sec, max_sec)
    if stop_event is None:
        time.sleep(delay)
        return
    end = time.time() + delay
    while time.time() < end:
        if stop_event.is_set():
            return
        time.sleep(min(0.25, max(0.0, end - time.time())))


def simulate_scroll(driver, steps: int = 3, stop_event=None):
    try:
        total_height = driver.execute_script("return Math.max(document.body.scrollHeight || 1200, 1200);")
        step_height = max(180, total_height // max(1, steps + 1))
        current = 0
        for _ in range(steps):
            if stop_event and stop_event.is_set():
                return
            current += step_height + random.randint(-40, 60)
            driver.execute_script(f"window.scrollTo({{top: {current}, behavior: 'smooth'}});")
            time.sleep(random.uniform(0.4, 0.9))
        driver.execute_script("window.scrollTo({top: 150, behavior: 'smooth'});")
        time.sleep(0.35)
    except Exception:
        pass


def wait_for_document_ready(driver, timeout: float = 15.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            state = driver.execute_script("return document.readyState;")
            if state in ("interactive", "complete"):
                return True
        except Exception:
            pass
        time.sleep(0.3)
    return False
