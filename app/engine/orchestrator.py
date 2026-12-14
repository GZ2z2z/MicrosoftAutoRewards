# -*- coding: utf-8 -*-
"""
Main execution orchestrator for Microsoft Rewards Desktop.
Coordinates headless Edge inspection, browser-free mobile DAPI check-in,
single-mode stealth Edge pipelines, cross-process profile/login locks,
truthful status persistence, and graceful shutdown.
"""

from __future__ import annotations

import gc
import inspect
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import psutil

from app.config import (
    APP_DIR,
    CONFIG_FILE,
    PROFILES_DIR,
    atomic_write_json,
    get_account_by_id,
    get_login_sentinel_file,
    get_snapshot_file,
    get_status_file,
    load_config,
    resolve_profile_dir,
)
from app.engine.browser import (
    cleanup_driver_process,
    create_driver,
    human_sleep,
    is_profile_browser_running,
    release_profile_locks,
)
from app.engine.claimer import claim_available_points
from app.engine.daily_tasks import run_daily_set, run_earn_daily_tasks
from app.engine.edge_browse import run_edge_30min_browsing
from app.engine.inspector import RewardsInspector
from app.engine.mobile_checkin import run_mobile_checkin
from app.engine.rewards_api import (
    ApiRewardsInspector,
    fetch_web_rewards_info,
    save_web_cookies_from_driver,
)
from app.engine.searcher import BingSearcher
from app.logger import logger
from app.models import DailySnapshot

_VALID_SEARCH_SOURCES = {"points_breakdown", "api_getuserinfo", "api", "getuserinfo", "in_browser_api"}
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_LOGIN_GRACE_SECONDS = 6.0


class ProfileLock:
    """
    Cross-process per-account file lock preventing concurrent browser profile access.
    Intentionally NEVER unlinks the lockfile on release to avoid classic inode races.
    """

    def __init__(self, profile_dir: Path):
        self.lock_file = Path(profile_dir) / ".rewards_runner.lock"
        self._handle = None

    def acquire(self) -> bool:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Use 'a+b' to avoid TOCTOU between exists() and open() and never truncate
            self._handle = open(self.lock_file, "a+b")
            self._handle.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except Exception:
            if self._handle:
                try:
                    self._handle.close()
                except Exception:
                    pass
                self._handle = None
            return False

    def release(self) -> None:
        if self._handle:
            try:
                self._handle.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self._handle.close()
            except Exception:
                pass
            self._handle = None
        # Do NOT unlink self.lock_file: unlinking breaks cross-process lock exclusion.


def _write_login_sentinel(prof_dir: Path, pid: int, account_id: str) -> None:
    create_time: Optional[float] = None
    try:
        create_time = float(psutil.Process(pid).create_time())
    except Exception:
        pass
    payload = {
        "pid": int(pid),
        "create_time": create_time,
        "launched_at": time.time(),
        "account_id": account_id,
        "profile_dir": str(Path(prof_dir).resolve()),
    }
    try:
        atomic_write_json(get_login_sentinel_file(prof_dir), payload)
    except Exception as e:
        logger.warn(f"写入登录会话标记失败: {e}", "auth")


def _remove_login_sentinel(prof_dir: Path) -> None:
    try:
        sentinel = Path(prof_dir) / ".login_session.json"
        sentinel.unlink(missing_ok=True)
    except Exception:
        pass


def is_profile_logging_in(prof_dir: Path) -> bool:
    """
    Cross-process check for an active manual Edge login session on `prof_dir`.
    Reads `<profile_dir>/.login_session.json` and verifies PID + create_time via psutil
    without creating any directories. Automatically cleans up stale sentinels.
    """
    try:
        target_dir = Path(prof_dir)
    except Exception:
        return False

    sentinel = target_dir / ".login_session.json"
    if not sentinel.exists():
        return False

    try:
        data = json.loads(sentinel.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            _remove_login_sentinel(target_dir)
            return False
    except Exception:
        return False

    pid = data.get("pid")
    expected_ct = data.get("create_time")
    launched_at = 0.0
    try:
        launched_at = float(data.get("launched_at") or 0.0)
    except Exception:
        launched_at = 0.0

    now = time.time()

    if isinstance(pid, int) and pid > 0:
        try:
            proc = psutil.Process(pid)
            if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                if expected_ct is not None:
                    if abs(float(proc.create_time()) - float(expected_ct)) <= 2.0:
                        return True
                    # PID was recycled by an unrelated process -> sentinel is stale
                    _remove_login_sentinel(target_dir)
                    return False
                return True
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
        except psutil.AccessDenied:
            # Process exists but cannot be queried -> conservatively treat as active if recent
            if launched_at <= 0 or (now - launched_at) < 86400:
                return True
        except Exception:
            pass

    # Brief startup grace window while Edge initializes
    if launched_at > 0 and 0.0 <= (now - launched_at) < _LOGIN_GRACE_SECONDS:
        return True

    # Edge launcher PID can hand off to a child browser process using the same --user-data-dir
    if (launched_at <= 0 or (now - launched_at) < 86400) and is_profile_browser_running(target_dir):
        return True

    _remove_login_sentinel(target_dir)
    return False


def _resolve_profile_dir_readonly(account_id: str) -> Optional[Path]:
    """Resolve an account's profile_dir without creating directories or mutating config."""
    if not account_id:
        return None
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                for acc in cfg.get("accounts") or []:
                    if isinstance(acc, dict) and acc.get("id") == account_id:
                        raw = acc.get("profile_dir") or f"profiles/{account_id}"
                        p = Path(raw)
                        return p if p.is_absolute() else (APP_DIR / p)
        except Exception:
            pass
    if _ACCOUNT_ID_RE.fullmatch(account_id):
        if account_id == "legacy_main" and (APP_DIR / "edge_profile").exists():
            return APP_DIR / "edge_profile"
        return PROFILES_DIR / account_id
    return None


def load_account_status(account_id: str) -> Dict[str, Any]:
    sf = get_status_file(account_id)
    if sf.exists():
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"date": "", "completed": False, "last_attempt_at": None, "last_error": None}


def load_cached_snapshot(account_id: str) -> Optional[Dict[str, Any]]:
    sf = get_snapshot_file(account_id)
    if sf.exists():
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return None


def is_account_completed_today(account_id: str) -> bool:
    st = load_account_status(account_id)
    return st.get("date") == date.today().isoformat() and bool(st.get("completed"))


def _safe_max_daily_attempts(sched_cfg: Optional[Dict[str, Any]], default: int = 2) -> int:
    try:
        raw = (sched_cfg or {}).get("max_daily_attempts", default)
        if raw is None or isinstance(raw, bool):
            return default
        return max(1, min(10, int(raw)))
    except Exception:
        return default


def _save_account_status(
    account_id: str,
    snapshot: Optional[DailySnapshot],
    gained: Optional[int] = None,
    error: Optional[str] = None,
    extra_flags: Optional[Dict[str, Any]] = None,
    increment_attempt: bool = False,
    update_last_attempt: Optional[bool] = None,
    max_daily_attempts: int = 2,
) -> Dict[str, Any]:
    """
    Persist per-account daily status atomically.
    - When snapshot is None (e.g. error/abort), preserves existing same-day points/streak/completed/missing_tasks.
    - When gained is None (e.g. inspect_account or error), preserves existing same-day gained.
    - When gained is an int, accumulates same-day gained across multiple runs.
    - Tracks same-day `daily_attempts` and `daily_limit_reached` against `max_daily_attempts`.
    - Only overwrites `last_attempt_at` when `update_last_attempt=True` (or omitted with `increment_attempt=True`).
    """
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today_str = date.today().isoformat()
    prev = load_account_status(account_id)
    same_day = prev.get("date") == today_str

    limit_cap = _safe_max_daily_attempts({"max_daily_attempts": max_daily_attempts}, default=2)
    prev_attempts = int(prev.get("daily_attempts", 0) or 0) if same_day else 0
    daily_attempts = prev_attempts + (1 if increment_attempt else 0)

    should_update_last = bool(increment_attempt) if update_last_attempt is None else bool(update_last_attempt)
    if should_update_last:
        last_attempt_at = now_str
    elif same_day:
        last_attempt_at = prev.get("last_attempt_at")
    else:
        last_attempt_at = None

    prev_gained = int(prev.get("gained", 0) or 0) if same_day else 0
    if gained is None:
        total_gained = prev_gained
    else:
        total_gained = prev_gained + max(0, int(gained))

    if snapshot is not None:
        completed = bool(snapshot.all_completed)
        if completed:
            completed_at = prev.get("completed_at") if (same_day and prev.get("completed_at")) else now_str
        else:
            completed_at = None
        points = int(snapshot.total_points or 0)
        streak = int(snapshot.streak_days or 0)
        missing_tasks = list(snapshot.missing_tasks or [])
    elif same_day:
        completed = bool(prev.get("completed", False))
        completed_at = prev.get("completed_at")
        points = int(prev.get("points", 0) or 0)
        streak = int(prev.get("streak", 0) or 0)
        missing_tasks = list(prev.get("missing_tasks") or [])
    else:
        completed = False
        completed_at = None
        points = 0
        streak = 0
        missing_tasks = []

    payload: Dict[str, Any] = {
        "date": today_str,
        "completed": completed,
        "completed_at": completed_at,
        "points": points,
        "streak": streak,
        "gained": total_gained,
        "missing_tasks": missing_tasks,
        "daily_attempts": daily_attempts,
        "daily_limit_reached": bool(not completed and daily_attempts >= limit_cap),
        "last_attempt_at": last_attempt_at,
        "last_error": error,
    }

    if same_day:
        for flag_key in (
            "punchcards_checked_date",
            "mobile_read_checked_date",
            "mobile_attempted_date",
            "mobile_geo_blocked",
        ):
            if flag_key in prev and prev.get(flag_key) is not None:
                payload[flag_key] = prev[flag_key]

    if extra_flags:
        for k, v in extra_flags.items():
            if v is None:
                continue
            # Never carry stale previous-day *_date flags into a rolled-over calendar date
            if k.endswith("_date") and isinstance(v, str) and v != today_str:
                continue
            payload[k] = v

    if (
        snapshot is not None
        and snapshot.mobile_checkin.region_mismatch
        and snapshot.mobile_checkin.dapi_completed
    ):
        payload["mobile_geo_blocked"] = True
        payload.setdefault("mobile_attempted_date", today_str)

    atomic_write_json(get_status_file(account_id), payload)
    return payload


def _log_mobile_region_mismatch_if_any(snapshot: Optional[DailySnapshot]) -> None:
    if snapshot is None:
        return
    mc = snapshot.mobile_checkin
    if mc.region_mismatch and mc.dapi_completed and not mc.completed:
        logger.warn(
            f"移动应用签到跨区未同步：DAPI({mc.dapi_country or 'unknown'}) 已签到，"
            f"但与官网区域({mc.web_country or 'unknown'})跨区不同步，官网仍显示 {mc.current}/{mc.target}；"
            "已标记区域同步限制，避免后台仅因此项无意义循环补跑。",
            "mobile",
        )


def _try_align_cross_region_heartbeat(
    account: Dict[str, Any],
    inspector: RewardsInspector,
    snapshot: Optional[DailySnapshot],
    stop_event: Optional[threading.Event] = None,
    attempted_countries: Optional[Set[str]] = None,
) -> Tuple[Optional[DailySnapshot], bool]:
    """
    When a live web snapshot shows cross-region mobile check-in mismatch (e.g. web=cn 0/1
    vs DAPI=us completed), issue AT MOST ONE browser-free SAAndroid type=103 heartbeat
    aligned to `web_country`. If it earns points (heartbeat_p > 0), reload snapshot once
    to verify 1/1.
    """
    if snapshot is None or (stop_event and stop_event.is_set()):
        return snapshot, False
    mc = snapshot.mobile_checkin
    wc = (mc.web_country or "").strip().lower()
    dc = (mc.dapi_country or "").strip().lower()
    if not (
        mc.available
        and not mc.completed
        and mc.region_mismatch
        and mc.dapi_completed
        and wc
        and dc
        and wc != dc
    ):
        return snapshot, False
    tried = attempted_countries if attempted_countries is not None else set()
    if wc in tried:
        return snapshot, False
    tried.add(wc)

    logger.info(
        f"检测到官网 ({wc}) 与 DAPI ({dc}) 跨区未同步 ({mc.current}/{mc.target})，"
        "正在纯 HTTP 定向补发一次移动连续心跳...",
        "mobile",
    )
    try:
        hb_res = run_mobile_checkin(
            driver=None,
            inspector=None,
            account=account,
            stop_event=stop_event,
            skip_read_to_earn=True,
            fallback_country=wc,
            force_heartbeat=True,
        )
    except Exception as e:
        logger.warn(f"跨区移动连续心跳补发异常: {e}", "mobile")
        return snapshot, False

    if stop_event and stop_event.is_set():
        return snapshot, False

    hb_p = int((hb_res or {}).get("heartbeat_p") or 0)
    if hb_p > 0:
        logger.info(
            f"跨区移动连续心跳补发实增 +{hb_p} 分，正在刷新官网快照确认 1/1...",
            "mobile",
        )
        try:
            refreshed = inspector.fetch_full_snapshot(save_cache=True, force_reload=True)
            if refreshed is not None:
                return refreshed, True
        except Exception as e:
            logger.warn(f"补发心跳后刷新快照失败: {e}", "inspector")
        return snapshot, True
    return snapshot, False


def _resolve_inspect_browser_mode(b_cfg: Dict[str, Any], headless: Optional[bool]) -> str:
    """All task inspection/fetching runs strictly headless so no Edge window ever pops up."""
    if headless is False:
        return "visible"
    return "headless"


def _resolve_pipeline_browser_mode(
    b_cfg: Dict[str, Any],
    silent: bool,
    run_set: Set[str],
    edge_already_done: bool = False,
) -> str:
    """
    Select ONE consistent browser mode for the entire pipeline session.
    - Strictly honors explicit `edge_browse_mode == "headless"` (never pops up a window).
    - Uses `headless` whenever `edge_browse` is not needed or already completed today.
    - Never flips mid-session from headless to headed.
    """
    pref = str(b_cfg.get("edge_browse_mode", "headless") or "headless").strip().lower()
    if pref not in ("visible", "background_window", "headless"):
        pref = "headless"
    if pref == "headless":
        return "headless"

    headless_for_tasks = bool(b_cfg.get("headless_for_tasks", True))
    needs_edge_telemetry = ("edge_browse" in run_set) and not edge_already_done

    if silent:
        if headless_for_tasks and not needs_edge_telemetry:
            return "headless"
        return "background_window"

    if pref == "visible":
        return "visible"
    if headless_for_tasks and not needs_edge_telemetry:
        return "headless"
    return "background_window"


def _extract_points_from_web_info(web_data: Optional[Dict[str, Any]]) -> Optional[int]:
    if not isinstance(web_data, dict):
        return None
    dash = web_data.get("dashboard") if isinstance(web_data.get("dashboard"), dict) else web_data
    if not isinstance(dash, dict):
        return None
    user_status = dash.get("userStatus") if isinstance(dash.get("userStatus"), dict) else {}
    pts = user_status.get("availablePoints")
    if pts is None:
        return None
    try:
        return int(float(pts))
    except Exception:
        return None


class RewardsOrchestrator:
    def __init__(self):
        self._run_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._is_running = False
        self._manual_stop_ts: float = 0.0
        self._login_sessions: Dict[str, Tuple[Path, float]] = {}
        self._login_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active_thread: Optional[threading.Thread] = None
        self._active_driver: Any = None
        self._active_profile_dir: Optional[Path] = None
        self._running_account_id: Optional[str] = None
        self._abort_lock = threading.Lock()
        self._abort_in_progress: bool = False
        self._last_run_skipped: bool = False

    def _set_active_driver(self, driver: Any) -> None:
        with self._state_lock:
            self._active_driver = driver

    def _take_active_driver(self, expected: Any = None) -> Any:
        with self._state_lock:
            drv = self._active_driver
            if drv is None:
                return None
            if expected is not None and drv is not expected:
                return None
            self._active_driver = None
            return drv

    def _set_active_run(
        self,
        thread: Optional[threading.Thread],
        account_id: Optional[str],
        profile_dir: Optional[Path] = None,
    ) -> None:
        with self._state_lock:
            self._active_thread = thread
            self._running_account_id = account_id
            self._active_profile_dir = profile_dir

    @property
    def is_running(self) -> bool:
        return self._is_running

    @property
    def running_account_id(self) -> Optional[str]:
        with self._state_lock:
            return self._running_account_id

    def clear_stop(self) -> None:
        """Reset stop flag and prior manual-stop timestamp at the beginning of a new run."""
        self._stop_event.clear()
        self._manual_stop_ts = 0.0

    def is_stop_requested(self) -> bool:
        return self._stop_event.is_set()

    def was_manually_stopped(self, within_seconds: Optional[float] = None) -> bool:
        if self._stop_event.is_set():
            return True
        if self._manual_stop_ts <= 0.0:
            return False
        if within_seconds is None:
            return True
        return (time.time() - self._manual_stop_ts) <= float(within_seconds)

    def get_progress(self) -> Dict[str, Any]:
        prog = logger.get_progress()
        if self._is_running and not prog.get("running"):
            prog = {
                **prog,
                "running": True,
                "account_id": prog.get("account_id") or (self.running_account_id or ""),
            }
        return prog

    def is_account_logging_in(self, account_id: Optional[str], profile_dir: Optional[Path] = None) -> bool:
        """
        Return True while a manual Edge login window for this account is active
        (checks both in-process sessions and cross-process .login_session.json sentinel).
        """
        if not account_id:
            return False

        with self._login_lock:
            entry = self._login_sessions.get(account_id)

        if entry is not None:
            prof_dir, launch_ts = entry
            if (time.time() - launch_ts) < _LOGIN_GRACE_SECONDS:
                return True
            if is_profile_logging_in(prof_dir) or is_profile_browser_running(prof_dir):
                return True
            with self._login_lock:
                cur = self._login_sessions.get(account_id)
                if cur and cur[1] == launch_ts:
                    self._login_sessions.pop(account_id, None)
            _remove_login_sentinel(prof_dir)
            return False

        target_dir = profile_dir or _resolve_profile_dir_readonly(account_id)
        if target_dir is not None:
            return is_profile_logging_in(target_dir)
        return False

    def _cleanup_driver(self, drv: Any, skip_quit: bool = False) -> None:
        """Invoke cleanup_driver_process, passing skip_quit=True when supported."""
        if drv is None:
            return
        if skip_quit:
            try:
                side_effect = getattr(cleanup_driver_process, "side_effect", None)
                target = side_effect if callable(side_effect) else cleanup_driver_process
                sig = inspect.signature(target)
                if "skip_quit" in sig.parameters:
                    cleanup_driver_process(drv, skip_quit=True)
                    return
            except (TypeError, ValueError):
                pass
        cleanup_driver_process(drv)

    def _force_abort_driver(self, drv: Any) -> None:
        """
        Abort an active WebDriver without blocking on a hung HTTP command:
        attempt drv.quit() briefly in a daemon thread, then terminate msedgedriver/chromedriver
        via cleanup_driver_process(drv, skip_quit=True) so a hung quit() cannot block again.
        """
        if drv is None:
            return
        quit_done = threading.Event()

        def _try_quit():
            try:
                drv.quit()
            except Exception:
                pass
            finally:
                quit_done.set()

        t = threading.Thread(target=_try_quit, name="DriverQuitAbort", daemon=True)
        t.start()
        quit_done.wait(timeout=0.6)

        try:
            self._cleanup_driver(drv, skip_quit=True)
        except Exception:
            pass

    def _abort_active_browser(self) -> None:
        waiter = threading.Event()
        try:
            deadline = time.time() + 1.5
            while True:
                drv = self._take_active_driver()
                if drv is not None:
                    self._force_abort_driver(drv)

                with self._state_lock:
                    still_running = self._is_running
                    prof_dir = self._active_profile_dir

                if not still_running:
                    break
                if time.time() >= deadline:
                    if prof_dir is not None and not is_profile_logging_in(prof_dir):
                        try:
                            release_profile_locks(prof_dir)
                        except Exception:
                            pass
                    break
                waiter.wait(0.1)
        finally:
            with self._abort_lock:
                self._abort_in_progress = False

    def request_stop(self) -> None:
        """
        Immediately signal stop, update UI progress, and asynchronously force-abort
        any active WebDriver/Edge process so blocked Selenium calls unblock right away.
        Idempotent across duplicate Stop clicks.
        """
        self._stop_event.set()
        self._manual_stop_ts = time.time()

        with self._state_lock:
            was_running = self._is_running
            acc_id = self._running_account_id or ""
            has_driver = self._active_driver is not None

        if was_running or has_driver:
            logger.set_progress(True, "正在停止...", 0, "正在中断任务并关闭浏览器...", acc_id)
            should_spawn = False
            with self._abort_lock:
                if not self._abort_in_progress:
                    self._abort_in_progress = True
                    should_spawn = True
            if should_spawn:
                logger.warn("收到停止指令，正在立即中断任务并关闭浏览器...", "system")
                threading.Thread(
                    target=self._abort_active_browser,
                    name="OrchestratorAbort",
                    daemon=True,
                ).start()
        else:
            logger.warn("收到停止指令，正在安全收尾...", "system")

    def shutdown(self, timeout: float = 8.0) -> bool:
        """
        Gracefully stop any active run, immediately abort active drivers so hung Selenium
        calls unblock right away, wait for the worker thread to unwind, and forcefully reap
        any surviving WebDriver/Edge processes.
        """
        with self._state_lock:
            was_running = self._is_running
            worker = self._active_thread
            prof_dir = self._active_profile_dir
            has_driver = self._active_driver is not None

        self._stop_event.set()
        if was_running:
            logger.info("正在等待自动化任务安全退出并释放浏览器资源...", "system")

        worker_alive = worker is not None and worker is not threading.current_thread() and worker.is_alive()
        if worker_alive and (was_running or has_driver):
            should_spawn = False
            with self._abort_lock:
                if not self._abort_in_progress:
                    self._abort_in_progress = True
                    should_spawn = True
            if should_spawn:
                threading.Thread(
                    target=self._abort_active_browser,
                    name="OrchestratorShutdownAbort",
                    daemon=True,
                ).start()

        if worker_alive:
            worker.join(timeout=max(0.5, float(timeout)))

        drv = self._take_active_driver()
        if drv is not None:
            try:
                self._cleanup_driver(drv, skip_quit=True)
            except Exception:
                pass
            if worker is not None and worker is not threading.current_thread() and worker.is_alive():
                worker.join(timeout=1.5)

        if (was_running or drv is not None) and prof_dir is not None and not is_profile_logging_in(prof_dir):
            try:
                release_profile_locks(prof_dir)
            except Exception:
                pass

        return not self._is_running

    def _interruptible_sleep(self, seconds: float) -> bool:
        """Sleep up to `seconds`, returning True immediately if stop_event is set."""
        if seconds <= 0:
            return self._stop_event.is_set()
        return self._stop_event.wait(timeout=seconds)

    def inspect_account(
        self,
        account_id: Optional[str] = None,
        headless: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch real-time account status snapshot strictly in headless Edge mode
        (never pops up a browser window) and release all browser/driver resources on exit.
        """
        if not self._run_lock.acquire(blocking=False):
            logger.warn("已有任务正在运行，请稍后再试。", "system")
            return None

        self.clear_stop()
        self._is_running = True
        cfg = load_config()
        account = get_account_by_id(cfg, account_id)
        if not account:
            self._is_running = False
            self._run_lock.release()
            return None

        acc_id = account["id"]
        prof_dir = resolve_profile_dir(account)
        if self.is_account_logging_in(acc_id, profile_dir=prof_dir):
            logger.warn(
                f"账号【{account.get('name') or acc_id}】正在手动登录中，已保护 Edge 窗口不被自动关闭；请在完成账号切换并手动关闭 Edge 后重试。",
                "auth",
            )
            self._is_running = False
            self._run_lock.release()
            return None

        self._set_active_run(threading.current_thread(), acc_id, prof_dir)
        p_lock = ProfileLock(prof_dir)
        lock_acquired = False
        browser_attempted = False
        driver = None
        try:
            if not p_lock.acquire():
                logger.warn(f"账号 {acc_id} 配置文件正被占用。", "system")
                return None
            lock_acquired = True

            b_cfg = cfg.get("browser") or {}
            s_cfg = cfg.get("schedule") or {}
            max_daily_attempts = _safe_max_daily_attempts(s_cfg)

            if self._stop_event.is_set():
                logger.warn("用户已手动停止实时检测。", "system")
                return None

            logger.set_progress(True, "inspect", 30, f"正在通过无头 Edge 实时检测 {account.get('email', acc_id)} 状态...", acc_id)
            mode = _resolve_inspect_browser_mode(b_cfg, headless)
            browser_attempted = True
            driver = create_driver(
                prof_dir,
                mode=mode,
                engine=b_cfg.get("engine", "edge"),
                stop_event=self._stop_event,
            )
            self._set_active_driver(driver)
            if self._stop_event.is_set():
                logger.warn("用户已手动停止实时检测，正在关闭浏览器。", "system")
                return None

            inspector = RewardsInspector(driver, account, stop_event=self._stop_event)
            if not inspector.is_logged_in(navigate=True):
                if self._stop_event.is_set():
                    logger.warn("用户已手动停止实时检测。", "system")
                    return None
                logger.warn("当前账号尚未登录微软 Rewards，请点击“登录账号”完成登录。", "auth")
                return None

            # Capture fresh CDP cookies for DAPI/session helpers
            save_web_cookies_from_driver(driver, account, stop_event=self._stop_event)

            if self._stop_event.is_set():
                logger.warn("用户已手动停止实时检测。", "system")
                return None

            logger.set_progress(True, "inspect", 65, "正在读取每日活动、日常任务、搜索额度与打卡状态...", acc_id)
            snap = inspector.fetch_full_snapshot(save_cache=True)
            if self._stop_event.is_set():
                logger.warn("用户已手动停止实时检测，跳过状态写入。", "system")
                return None

            aligned_ok = False
            if (cfg.get("tasks") or {}).get("mobile_checkin", True):
                snap, aligned_ok = _try_align_cross_region_heartbeat(
                    account,
                    inspector,
                    snap,
                    stop_event=self._stop_event,
                )
            if self._stop_event.is_set():
                logger.warn("用户已手动停止实时检测，跳过状态写入。", "system")
                return None

            inspect_extra_flags = {"mobile_geo_blocked": False} if (aligned_ok and snap and snap.mobile_checkin.completed) else None
            save_web_cookies_from_driver(driver, account, stop_event=self._stop_event)
            _save_account_status(
                acc_id,
                snap,
                gained=None,
                extra_flags=inspect_extra_flags,
                increment_attempt=False,
                update_last_attempt=False,
                max_daily_attempts=max_daily_attempts,
            )
            _log_mobile_region_mismatch_if_any(snap)
            edge_txt = (
                f"{snap.edge_browse.current_min}/{snap.edge_browse.target_min} 分钟"
                if snap.edge_browse.available
                else "无此项"
            )
            logger.success(
                f"实时检测完成 | 总积分: {snap.total_points} | 搜索: {snap.search.current}/{snap.search.max_points} | "
                f"日常: {snap.earn_daily_points_current}/{snap.earn_daily_points_max} | "
                f"移动签到: {snap.mobile_checkin.current}/{snap.mobile_checkin.target} | "
                f"Edge: {edge_txt}",
                "inspector",
            )
            return snap.to_dict()
        except Exception as e:
            if self._stop_event.is_set():
                logger.warn("用户已手动停止任务，浏览器已安全释放。", "system")
                return None
            logger.error(f"实时检测异常: {e}", "inspector")
            return None
        finally:
            remaining_driver = self._take_active_driver(driver)
            if remaining_driver is not None:
                self._cleanup_driver(remaining_driver)
            if lock_acquired and browser_attempted and not is_profile_logging_in(prof_dir):
                release_profile_locks(prof_dir)
            p_lock.release()
            self._set_active_run(None, None, None)
            self._is_running = False
            logger.set_progress(
                False,
                "idle",
                0,
                "已停止" if self._stop_event.is_set() else "就绪",
                acc_id,
            )
            self._run_lock.release()
            gc.collect()

    def login_account(self, account_id: Optional[str] = None) -> bool:
        """
        Launch a native detached Edge window pointed at this account's isolated profile_dir,
        recording a cross-process .login_session.json sentinel so --silent-run and cache cleanup
        never kill active login windows.
        """
        cfg = load_config()
        account = get_account_by_id(cfg, account_id)
        if not account:
            logger.warn("未找到指定账号配置。", "auth")
            return False

        acc_id = account["id"]
        prof_dir = resolve_profile_dir(account)

        if self.is_account_logging_in(acc_id, profile_dir=prof_dir):
            logger.info(
                f"【{account.get('name') or acc_id}】的 Edge 登录窗口正在开启中，请在浏览器内完成切换与登录后自行手动关闭窗口（程序不会自动关闭它）。",
                "auth",
            )
            return True

        # Hold ProfileLock across profile cleanup, Edge launch, and sentinel write to eliminate TOCTOU races
        probe_lock = ProfileLock(prof_dir)
        if not probe_lock.acquire():
            logger.warn(
                f"账号【{account.get('name') or acc_id}】当前正在执行自动化任务，请等待任务完成或点击停止后再打开登录窗口。",
                "auth",
            )
            return False

        try:
            release_profile_locks(prof_dir)

            if sys.platform == "win32":
                edge_candidates = [
                    os.path.join(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"), r"Microsoft\Edge\Application\msedge.exe"),
                    os.path.join(os.environ.get("PROGRAMFILES", r"C:\Program Files"), r"Microsoft\Edge\Application\msedge.exe"),
                    os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Microsoft\Edge\Application\msedge.exe"),
                ]
                edge_exe = next((p for p in edge_candidates if os.path.exists(p)), None)
                if not edge_exe:
                    logger.error("未在本机找到 Microsoft Edge 安装路径。", "auth")
                    return False

                with self._login_lock:
                    self._login_sessions[acc_id] = (prof_dir.resolve(), time.time())

                DETACHED_PROCESS = 0x00000008
                CREATE_NEW_PROCESS_GROUP = 0x00000200
                try:
                    proc = subprocess.Popen(
                        [
                            edge_exe,
                            f"--user-data-dir={prof_dir.resolve()}",
                            "--no-first-run",
                            "--no-default-browser-check",
                            "edge://settings/profiles",
                            "https://rewards.bing.com/dashboard",
                        ],
                        creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
                        close_fds=True,
                    )
                except Exception as e:
                    with self._login_lock:
                        self._login_sessions.pop(acc_id, None)
                    _remove_login_sentinel(prof_dir)
                    logger.error(f"启动 Edge 登录窗口失败: {e}", "auth")
                    return False

                _write_login_sentinel(prof_dir, proc.pid, acc_id)
                target_email = account.get("email") or "目标微软账号"
                logger.success(
                    f"已为【{account.get('name') or account['id']}】打开独立 Edge 登录窗口（不会自动关闭）：\n"
                    f"  1) 【必做】先在第 1 个标签页 (edge://settings/profiles) 登录 {target_email} 的 Edge 浏览器配置文件（若自动登录了系统默认账号请先注销再切换；Edge 30 分钟浏览打卡强依赖此浏览器级 Profile 绑定）；\n"
                    f"  2) 再切换到第 2 个标签页 (rewards.bing.com/dashboard) 确认 {target_email} 的网页登录态正常；\n"
                    "  3) 两处均确认登录后请自行手动关闭该 Edge 窗口保存配置，回到本软件点击「实时检测状态」即可。",
                    "auth",
                )
                return True

            # Non-Windows fallback using Selenium visible mode
            driver = create_driver(prof_dir, mode="visible", engine="edge")
            driver.get("https://rewards.bing.com/dashboard")
            return True
        finally:
            probe_lock.release()

    def run_pipeline(
        self,
        account_id: Optional[str] = None,
        modules: Optional[List[str]] = None,
        silent: bool = False,
        force: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Execute automated tasks (full suite or selected modules) with:
        - Phase 0: Browser-free mobile check-in & Read-to-Earn via DAPI before opening Edge
        - Single consistent browser session across all desktop tasks and Edge browsing (no mode flip)
        - Randomized task order across daily_set / earn_tasks / bing_search
        - Fresh CDP cookie export before browser close & full process cleanup
        """
        if not self._run_lock.acquire(blocking=False):
            self._last_run_skipped = True
            logger.warn("已有自动化任务在运行中，本次启动已跳过。", "system")
            return None

        self.clear_stop()
        self._last_run_skipped = False
        self._is_running = True
        cfg = load_config()
        account = get_account_by_id(cfg, account_id)
        if not account:
            self._last_run_skipped = True
            self._is_running = False
            self._run_lock.release()
            return None

        acc_id = account["id"]
        prof_dir = resolve_profile_dir(account)
        if self.is_account_logging_in(acc_id, profile_dir=prof_dir):
            self._last_run_skipped = True
            logger.warn(
                f"账号【{account.get('name') or acc_id}】正在手动登录中，已保护 Edge 窗口不被自动关闭；请在完成账号切换并手动关闭 Edge 后重试。",
                "auth",
            )
            self._is_running = False
            self._run_lock.release()
            return None

        self._set_active_run(threading.current_thread(), acc_id, prof_dir)
        p_lock = ProfileLock(prof_dir)
        lock_acquired = False
        browser_attempted = False
        driver = None
        start_points: Optional[int] = None
        end_snapshot: Optional[DailySnapshot] = None
        extra_flags: Dict[str, Any] = {}
        max_daily_attempts = 2
        run_start_date = date.today().isoformat()
        explicit_single = bool(modules)

        try:
            if not p_lock.acquire():
                self._last_run_skipped = True
                logger.warn("账号浏览器配置文件正在被另一个进程使用，本次跳过。", "system")
                return None
            lock_acquired = True

            t_cfg = cfg.get("tasks") or {}
            b_cfg = cfg.get("browser") or {}
            s_cfg = cfg.get("schedule") or {}
            today_str = run_start_date
            prev_status = load_account_status(acc_id)
            cached_snap = load_cached_snapshot(acc_id)
            cached_is_today = bool(
                isinstance(cached_snap, dict) and str(cached_snap.get("timestamp") or "").startswith(today_str)
            )
            cached_edge_done = bool(
                cached_is_today and ((cached_snap or {}).get("edge_browse") or {}).get("completed")
            )

            # Defense-in-depth daily retry cap: max 1 initial run + 1 retry (2 total) per day on scheduled runs
            max_daily_attempts = _safe_max_daily_attempts(s_cfg)
            if (
                silent
                and not force
                and not explicit_single
                and prev_status.get("date") == today_str
                and not bool(prev_status.get("completed"))
                and int(prev_status.get("daily_attempts", 0) or 0) >= max_daily_attempts
            ):
                self._last_run_skipped = True
                logger.info(
                    f"账号 【{account.get('email', acc_id)}】 今日已执行 {prev_status.get('daily_attempts')}/{max_daily_attempts} 次（含 1 次补跑）仍未全部完成，当天已禁止自动再跑。",
                    "scheduler",
                )
                return None

            def _should_record_attempt() -> bool:
                return (not explicit_single) and (date.today().isoformat() == run_start_date)

            if modules:
                run_set: Set[str] = {m for m in modules if m}
            else:
                run_set = {k for k, v in t_cfg.items() if v}

            read_delay_min = float(b_cfg.get("mobile_read_delay_min", 18.0))
            read_delay_max = float(b_cfg.get("mobile_read_delay_max", 42.0))

            did_work = False
            mobile_needs_browser_bootstrap = False
            mobile_handled_in_phase0 = False
            pre_phase0_points: Optional[int] = None
            aligned_hb_countries: Set[str] = set()
            cached_mob = (
                (cached_snap.get("mobile_checkin") or {})
                if isinstance(cached_snap, dict) and isinstance(cached_snap.get("mobile_checkin"), dict)
                else {}
            )
            cached_web_country = str(cached_mob.get("web_country") or "").strip().lower()

            # ---------------------------------------------------------------
            # Phase 0: Browser-free Mobile Check-in & Read-to-Earn (BEFORE Edge)
            # ---------------------------------------------------------------
            if "mobile_checkin" in run_set and not self._stop_event.is_set():
                mob_read_checked = (
                    prev_status.get("date") == today_str
                    and prev_status.get("mobile_read_checked_date") == today_str
                )
                mob_attempted_today = (
                    prev_status.get("date") == today_str
                    and prev_status.get("mobile_attempted_date") == today_str
                )
                cached_mob_completed = bool(cached_is_today and cached_mob.get("completed"))
                cached_mob_dapi_done = bool(cached_is_today and cached_mob.get("dapi_completed"))
                cached_mob_region_mismatch = bool(cached_is_today and cached_mob.get("region_mismatch"))
                cached_mob_incomplete_today = bool(
                    cached_is_today and cached_mob.get("available") and not cached_mob.get("completed")
                )
                force_hb_phase0 = bool(
                    cached_mob_region_mismatch
                    or cached_mob_incomplete_today
                    or (explicit_single and not cached_mob_completed)
                )

                if not explicit_single and cached_mob_completed and mob_read_checked:
                    logger.success("移动应用每日签到与阅读任务今日已完成，零开销跳过。", "mobile")
                    mobile_handled_in_phase0 = True
                elif (
                    not explicit_single
                    and mob_attempted_today
                    and prev_status.get("mobile_geo_blocked")
                    and (mob_read_checked or not cached_mob_dapi_done)
                ):
                    logger.info(
                        "今日已检查移动应用 DAPI 签到（受区域同步限制），跳过重复执行。",
                        "mobile",
                    )
                    mobile_handled_in_phase0 = True
                else:
                    # Capture pre-mobile point baseline via lightweight API if web cookies exist
                    try:
                        pre_phase0_points = _extract_points_from_web_info(
                            fetch_web_rewards_info(account, stop_event=self._stop_event)
                        )
                    except Exception:
                        pre_phase0_points = None

                    if self._stop_event.is_set():
                        logger.warn("用户已手动停止任务。", "system")
                        _save_account_status(
                            acc_id,
                            None,
                            gained=None,
                            extra_flags=extra_flags,
                            update_last_attempt=False,
                            max_daily_attempts=max_daily_attempts,
                        )
                        return None

                    logger.set_progress(True, "mobile_checkin", 10, "正在执行移动应用每日签到 (零浏览器 DAPI)...", acc_id)
                    mob_res = run_mobile_checkin(
                        driver=None,
                        inspector=None,
                        account=account,
                        stop_event=self._stop_event,
                        skip_read_to_earn=(mob_read_checked and not explicit_single),
                        read_delay_min=read_delay_min,
                        read_delay_max=read_delay_max,
                        fallback_country=cached_web_country,
                        force_heartbeat=force_hb_phase0,
                    )

                    if mob_res.get("needs_oauth_bootstrap"):
                        mobile_needs_browser_bootstrap = True
                        logger.info("移动签到 OAuth 尚未初始化，将在打开 Edge 浏览器后自动完成首次授权。", "mobile")
                    else:
                        mobile_handled_in_phase0 = True
                        hb_p = int(mob_res.get("heartbeat_p") or 0)
                        hb_country = str(mob_res.get("heartbeat_country") or "").strip().lower()
                        for att_c in mob_res.get("attempted_heartbeat_countries") or []:
                            c_norm = str(att_c or "").strip().lower()
                            if c_norm:
                                aligned_hb_countries.add(c_norm)
                        if hb_p > 0 and hb_country:
                            aligned_hb_countries.add(hb_country)
                        if not mob_res.get("skipped") or hb_p > 0:
                            did_work = True
                        if not self._stop_event.is_set() and not mob_res.get("error"):
                            extra_flags["mobile_attempted_date"] = today_str
                            extra_flags["mobile_geo_blocked"] = False if hb_p > 0 else bool(mob_res.get("geo_blocked"))
                            if mob_res.get("read_to_earn_checked"):
                                extra_flags["mobile_read_checked_date"] = today_str

                        # Standalone mobile_checkin module: finish 100% browser-free!
                        desktop_modules = run_set - {"mobile_checkin"}
                        if not desktop_modules:
                            if self._stop_event.is_set():
                                logger.warn("已停止移动签到任务，跳过核验快照。", "mobile")
                                _save_account_status(
                                    acc_id,
                                    None,
                                    gained=None,
                                    extra_flags=extra_flags,
                                    update_last_attempt=False,
                                    max_daily_attempts=max_daily_attempts,
                                )
                                return None

                            logger.set_progress(True, "verify", 90, "正在通过轻量化 API 同步移动签到结果...", acc_id)
                            try:
                                api_prev = None
                                if hb_p > 0 and isinstance(cached_snap, dict):
                                    # Clear stale 0/1 mobile_checkin so fresh heartbeat_p > 0 is not masked
                                    api_prev = {k: v for k, v in cached_snap.items() if k != "mobile_checkin"}
                                end_snapshot = ApiRewardsInspector(account).fetch_full_snapshot(
                                    prev_snapshot=api_prev,
                                    save_cache=True,
                                    stop_event=self._stop_event,
                                )
                            except Exception:
                                end_snapshot = None

                            if self._stop_event.is_set():
                                logger.warn("已停止移动签到任务，保留当日状态。", "mobile")
                                _save_account_status(
                                    acc_id,
                                    None,
                                    gained=None,
                                    extra_flags=extra_flags,
                                    update_last_attempt=False,
                                    max_daily_attempts=max_daily_attempts,
                                )
                                return None

                            gained_opt: Optional[int] = None
                            if end_snapshot is not None and pre_phase0_points is not None:
                                gained_opt = max(0, end_snapshot.total_points - pre_phase0_points)

                            record_attempt = _should_record_attempt()
                            _save_account_status(
                                acc_id,
                                end_snapshot,
                                gained=gained_opt,
                                error=mob_res.get("error"),
                                extra_flags=extra_flags,
                                increment_attempt=record_attempt,
                                update_last_attempt=record_attempt,
                                max_daily_attempts=max_daily_attempts,
                            )
                            _log_mobile_region_mismatch_if_any(end_snapshot)
                            if end_snapshot is not None:
                                return end_snapshot.to_dict()
                            return load_cached_snapshot(acc_id) or mob_res

                        # Randomized human separation gap before opening desktop Edge
                        if not self._stop_event.is_set() and not mob_res.get("skipped"):
                            gap_sec = random.uniform(5.0, 14.0)
                            logger.info(
                                f"移动 DAPI 任务结束，自然间隔 {gap_sec:.1f} 秒后再启动桌面 Edge...",
                                "system",
                            )
                            if self._interruptible_sleep(gap_sec):
                                logger.warn("用户已手动停止任务，取消启动桌面浏览器。", "system")
                                _save_account_status(
                                    acc_id,
                                    None,
                                    gained=None,
                                    extra_flags=extra_flags,
                                    update_last_attempt=False,
                                    max_daily_attempts=max_daily_attempts,
                                )
                                return None

            if self._stop_event.is_set():
                logger.warn("用户已手动停止任务。", "system")
                _save_account_status(
                    acc_id,
                    None,
                    gained=None,
                    extra_flags=extra_flags,
                    update_last_attempt=False,
                    max_daily_attempts=max_daily_attempts,
                )
                return None

            # ---------------------------------------------------------------
            # Phase 1 & 2: Single Consistent Browser Session (NO mode flipping)
            # ---------------------------------------------------------------
            session_mode = _resolve_pipeline_browser_mode(
                b_cfg,
                silent=silent,
                run_set=run_set,
                edge_already_done=cached_edge_done,
            )
            logger.set_progress(
                True,
                "boot",
                16,
                f"正在启动浏览器 ({session_mode}, {account.get('email', acc_id)})...",
                acc_id,
            )
            browser_attempted = True
            driver = create_driver(
                prof_dir,
                mode=session_mode,
                engine=b_cfg.get("engine", "edge"),
                stop_event=self._stop_event,
            )
            self._set_active_driver(driver)
            if self._stop_event.is_set():
                logger.warn("用户已手动停止任务，正在关闭浏览器。", "system")
                _save_account_status(
                    acc_id,
                    None,
                    gained=None,
                    extra_flags=extra_flags,
                    update_last_attempt=False,
                    max_daily_attempts=max_daily_attempts,
                )
                return None

            inspector = RewardsInspector(driver, account, stop_event=self._stop_event)

            if not inspector.is_logged_in(navigate=True):
                if self._stop_event.is_set():
                    logger.warn("用户已手动停止任务。", "system")
                    _save_account_status(
                        acc_id,
                        None,
                        gained=None,
                        extra_flags=extra_flags,
                        update_last_attempt=False,
                        max_daily_attempts=max_daily_attempts,
                    )
                    return None
                if silent or session_mode != "visible":
                    msg = (
                        f"账号 {account.get('email', acc_id)} 未登录微软 Rewards，"
                        f"{'静默' if silent else session_mode}模式无法交互登录，请先点击“登录账号”完成登录。"
                    )
                    logger.error(msg, "auth")
                    record_attempt = _should_record_attempt()
                    _save_account_status(
                        acc_id,
                        None,
                        gained=None,
                        error=msg,
                        extra_flags=extra_flags,
                        increment_attempt=record_attempt,
                        update_last_attempt=record_attempt,
                        max_daily_attempts=max_daily_attempts,
                    )
                    return None

                logger.info("检测到尚未登录，请在打开的可见浏览器窗口中登录微软账号...", "auth")
                if not inspector.wait_for_interactive_login(timeout_sec=240, stop_event=self._stop_event):
                    if self._stop_event.is_set():
                        logger.warn("等待登录过程中收到停止指令，已安全退出。", "auth")
                        _save_account_status(
                            acc_id,
                            None,
                            gained=None,
                            extra_flags=extra_flags,
                            update_last_attempt=False,
                            max_daily_attempts=max_daily_attempts,
                        )
                    else:
                        _save_account_status(
                            acc_id,
                            None,
                            gained=None,
                            error="登录超时",
                            extra_flags=extra_flags,
                            update_last_attempt=False,
                            max_daily_attempts=max_daily_attempts,
                        )
                    return None

            # Export fresh CDP cookies immediately after login check
            save_web_cookies_from_driver(driver, account, stop_event=self._stop_event)

            if self._stop_event.is_set():
                logger.warn("用户已手动停止任务。", "system")
                _save_account_status(
                    acc_id,
                    None,
                    gained=None,
                    extra_flags=extra_flags,
                    update_last_attempt=False,
                    max_daily_attempts=max_daily_attempts,
                )
                return None

            logger.set_progress(True, "pre_scan", 22, "正在实时扫描任务起始状态...", acc_id)
            pre_snap = inspector.fetch_full_snapshot(save_cache=True)
            if self._stop_event.is_set():
                logger.warn("用户已手动停止任务，保留当日状态。", "system")
                _save_account_status(
                    acc_id,
                    None,
                    gained=None,
                    extra_flags=extra_flags,
                    update_last_attempt=False,
                    max_daily_attempts=max_daily_attempts,
                )
                return None

            # Cross-region mobile heartbeat auto-alignment (at most 1 browser-free type=103 if web still 0/1)
            if "mobile_checkin" in run_set and not mobile_needs_browser_bootstrap and not self._stop_event.is_set():
                pre_snap, aligned_ok = _try_align_cross_region_heartbeat(
                    account,
                    inspector,
                    pre_snap,
                    stop_event=self._stop_event,
                    attempted_countries=aligned_hb_countries,
                )
                if aligned_ok:
                    did_work = True
                    extra_flags["mobile_geo_blocked"] = False
                if self._stop_event.is_set():
                    logger.warn("用户已手动停止任务，保留当日状态。", "system")
                    _save_account_status(
                        acc_id,
                        None,
                        gained=None,
                        extra_flags=extra_flags,
                        update_last_attempt=False,
                        max_daily_attempts=max_daily_attempts,
                    )
                    return None

            start_points = pre_phase0_points if pre_phase0_points is not None else pre_snap.total_points
            logger.info(
                f"任务前快照 | 积分: {pre_snap.total_points} | 连胜: {pre_snap.streak_days} 天 | "
                f"搜索: {pre_snap.search.current}/{pre_snap.search.max_points} | "
                f"待完成: {', '.join(pre_snap.missing_tasks) if pre_snap.missing_tasks else '无'}",
                "system",
            )

            # First-time OAuth fallback for mobile_checkin (only when Phase 0 needed browser bootstrap)
            if (
                mobile_needs_browser_bootstrap
                and not mobile_handled_in_phase0
                and "mobile_checkin" in run_set
                and not self._stop_event.is_set()
            ):
                mob_read_checked = (
                    prev_status.get("date") == today_str
                    and prev_status.get("mobile_read_checked_date") == today_str
                )
                logger.set_progress(True, "mobile_checkin", 30, "正在通过 Edge 首次初始化移动签到 OAuth...", acc_id)
                pre_mob_tile = (
                    {
                        "available": True,
                        "current": pre_snap.mobile_checkin.current,
                        "target": pre_snap.mobile_checkin.target,
                    }
                    if pre_snap.mobile_checkin.available
                    else {}
                )
                mob_res = run_mobile_checkin(
                    driver=driver,
                    inspector=inspector,
                    account=account,
                    stop_event=self._stop_event,
                    pre_tile=pre_mob_tile,
                    skip_read_to_earn=(mob_read_checked and not explicit_single),
                    read_delay_min=read_delay_min,
                    read_delay_max=read_delay_max,
                    fallback_country=pre_snap.mobile_checkin.web_country or cached_web_country,
                    force_heartbeat=bool(pre_snap.mobile_checkin.available and not pre_snap.mobile_checkin.completed),
                )
                if not mob_res.get("skipped"):
                    did_work = True
                if not self._stop_event.is_set() and not mob_res.get("error"):
                    extra_flags["mobile_attempted_date"] = today_str
                    extra_flags["mobile_geo_blocked"] = bool(mob_res.get("geo_blocked"))
                    if mob_res.get("read_to_earn_checked"):
                        extra_flags["mobile_read_checked_date"] = today_str

            # Randomized execution order across core desktop modules
            core_tasks = [m for m in ("daily_set", "earn_tasks", "bing_search") if m in run_set]
            if len(core_tasks) > 1:
                random.shuffle(core_tasks)
                logger.info(f"本轮桌面任务随机顺序: {' -> '.join(core_tasks)}", "system")

            step_progress_base = 34
            step_progress_span = 36
            total_core = max(1, len(core_tasks))

            for idx, task_name in enumerate(core_tasks):
                if self._stop_event.is_set():
                    break
                pct = step_progress_base + int((idx / total_core) * step_progress_span)
                ran_this_step = False

                if task_name == "daily_set":
                    ds_done = (
                        pre_snap.daily_set_current >= pre_snap.daily_set_target
                        and not any(not c.completed and not c.locked for c in pre_snap.daily_set_cards)
                    )
                    if ds_done and not explicit_single:
                        logger.success(
                            f"每日活动已达标 ({pre_snap.daily_set_current}/{pre_snap.daily_set_target})，零开销跳过。",
                            "daily",
                        )
                    else:
                        logger.set_progress(True, "daily_set", pct, "正在执行每日活动 (Daily Set)...", acc_id)
                        ds_res = run_daily_set(
                            driver,
                            inspector,
                            stop_event=self._stop_event,
                            pre_snap=pre_snap,
                        )
                        if (ds_res or {}).get("executed", 0) > 0:
                            did_work = True
                            ran_this_step = True

                elif task_name == "earn_tasks":
                    has_pending_daily = any(not c.completed and not c.locked for c in pre_snap.earn_daily_cards) or (
                        not pre_snap.earn_daily_cards
                        and pre_snap.earn_daily_points_max > 0
                        and pre_snap.earn_daily_points_current < pre_snap.earn_daily_points_max
                    )
                    has_pending_punch = any(not c.completed and not c.locked for c in pre_snap.punch_cards)
                    punch_checked_today = (
                        prev_status.get("date") == today_str
                        and prev_status.get("punchcards_checked_date") == today_str
                    )
                    if not explicit_single and not has_pending_daily and (not has_pending_punch or punch_checked_today):
                        logger.success("日常任务与今日周期打卡均已处理完成，零开销跳过。", "daily")
                    else:
                        logger.set_progress(True, "earn_tasks", pct, "正在执行日常任务与周期打卡...", acc_id)
                        earn_res = run_earn_daily_tasks(
                            driver,
                            inspector,
                            stop_event=self._stop_event,
                            pre_snap=pre_snap,
                        )
                        if (earn_res or {}).get("executed", 0) > 0:
                            did_work = True
                            ran_this_step = True
                        if not self._stop_event.is_set():
                            extra_flags["punchcards_checked_date"] = today_str

                elif task_name == "bing_search":
                    sr_src = (pre_snap.search.source or "").strip().lower()
                    sr_done = (
                        sr_src in _VALID_SEARCH_SOURCES
                        and pre_snap.search.max_points > 0
                        and pre_snap.search.current >= pre_snap.search.max_points
                    )
                    if sr_done and not explicit_single:
                        logger.success(
                            f"必应桌面搜索已满额 ({pre_snap.search.current}/{pre_snap.search.max_points} 分)，零开销跳过。",
                            "search",
                        )
                    else:
                        logger.set_progress(True, "bing_search", pct, "正在执行必应桌面搜索 (实时核验限额)...", acc_id)
                        searcher = BingSearcher(driver, inspector)
                        sr_res = searcher.perform_searches(
                            min_delay=float(b_cfg.get("min_search_delay", 20.0)),
                            max_delay=float(b_cfg.get("max_search_delay", 45.0)),
                            stop_event=self._stop_event,
                            pre_search_status=pre_snap.search,
                            account_id=acc_id,
                        )
                        if (sr_res or {}).get("searches_run", 0) > 0:
                            did_work = True
                            ran_this_step = True

                # Brief natural pause between executed desktop tasks
                if ran_this_step and idx < len(core_tasks) - 1 and not self._stop_event.is_set():
                    human_sleep(1.5, 4.0, self._stop_event)

            # Auto-Claim after core tasks (before Edge browsing)
            if "auto_claim" in run_set and not self._stop_event.is_set():
                claim_hint = None if (did_work or explicit_single) else pre_snap.claimable_points
                if claim_hint is None or claim_hint > 0:
                    logger.set_progress(True, "auto_claim", 74, "正在检查并领取待入账积分...", acc_id)
                    claim_res = claim_available_points(
                        driver,
                        inspector,
                        pre_claimable=claim_hint,
                        stop_event=self._stop_event,
                    )
                    if (claim_res or {}).get("claimed", 0) > 0 or (claim_res or {}).get("clicked", 0) > 0:
                        did_work = True

            # Edge 30-min Browsing (reuses the SAME consistent single-mode session!)
            if "edge_browse" in run_set and not self._stop_event.is_set():
                edge_available = pre_snap.edge_browse.available
                edge_done = edge_available and pre_snap.edge_browse.completed
                if not edge_available and not explicit_single:
                    logger.info("当前账号未包含【Edge 30分钟浏览】任务，跳过。", "edge_browse")
                elif edge_done and not explicit_single:
                    logger.success(
                        f"Edge 浏览打卡已达标 ({pre_snap.edge_browse.current_min}/{pre_snap.edge_browse.target_min} 分钟)，跳过。",
                        "edge_browse",
                    )
                else:
                    logger.set_progress(True, "edge_browse", 80, "正在执行 Edge 30 分钟浏览打卡...", acc_id)
                    init_edge_tile = (
                        {
                            "current": pre_snap.edge_browse.current_min,
                            "target": pre_snap.edge_browse.target_min,
                        }
                        if edge_available
                        else None
                    )
                    run_edge_30min_browsing(
                        driver,
                        inspector,
                        max_extra_minutes=int(b_cfg.get("edge_browse_max_extra_min", 15)),
                        stop_event=self._stop_event,
                        progress_cb=lambda c, t: logger.set_progress(
                            True,
                            "edge_browse",
                            80 + int(15 * (c / max(1, t))),
                            f"Edge 浏览中: {c}/{t} 分钟",
                            acc_id,
                        ),
                        initial_tile=init_edge_tile,
                        profile_dir=prof_dir,
                    )
                    did_work = True
                    if "auto_claim" in run_set and not self._stop_event.is_set():
                        claim_available_points(
                            driver,
                            inspector,
                            pre_claimable=None,
                            stop_event=self._stop_event,
                        )

            # Export fresh CDP cookies before closing browser (skip when user stopped)
            if not self._stop_event.is_set():
                try:
                    save_web_cookies_from_driver(driver, account, stop_event=self._stop_event)
                except Exception:
                    pass

            # Skip post-verify snapshot when stop_event is set
            if self._stop_event.is_set():
                logger.warn("用户已手动停止任务，跳过终态核验并保留当日状态。", "system")
                _save_account_status(
                    acc_id,
                    None,
                    gained=None,
                    extra_flags=extra_flags,
                    update_last_attempt=False,
                    max_daily_attempts=max_daily_attempts,
                )
                return None

            # Final Truthful Post-Verification Snapshot
            if did_work:
                logger.set_progress(True, "verify", 96, "正在实时核验所有任务最终完成状态...", acc_id)
                end_snapshot = inspector.fetch_full_snapshot(save_cache=True)
                if self._stop_event.is_set():
                    logger.warn("用户已手动停止任务，保留当日状态。", "system")
                    _save_account_status(
                        acc_id,
                        None,
                        gained=None,
                        extra_flags=extra_flags,
                        update_last_attempt=False,
                        max_daily_attempts=max_daily_attempts,
                    )
                    return None
            else:
                logger.set_progress(True, "verify", 96, "所有已开启模块均为最新完成状态，复用起始快照。", acc_id)
                end_snapshot = pre_snap

            gained = max(0, end_snapshot.total_points - int(start_points or 0))
            record_attempt = _should_record_attempt()
            saved_status = _save_account_status(
                acc_id,
                end_snapshot,
                gained=gained,
                extra_flags=extra_flags,
                increment_attempt=record_attempt,
                update_last_attempt=record_attempt,
                max_daily_attempts=max_daily_attempts,
            )
            _log_mobile_region_mismatch_if_any(end_snapshot)

            if end_snapshot.all_completed:
                logger.success(
                    f"全套任务核验通过！总积分: {end_snapshot.total_points} (+{gained}) | 连胜: {end_snapshot.streak_days} 天",
                    "verify",
                )
            else:
                attempts_now = int(saved_status.get("daily_attempts", 0) or 0)
                limit_note = (
                    f" | 今日已达上限 ({attempts_now}/{max_daily_attempts})，当天不再自动补跑"
                    if (not explicit_single and attempts_now >= max_daily_attempts)
                    else ""
                )
                logger.warn(
                    f"本轮执行完毕，总积分: {end_snapshot.total_points} (+{gained}) | "
                    f"未达标项: {', '.join(end_snapshot.missing_tasks)}{limit_note}",
                    "verify",
                )

            return end_snapshot.to_dict()
        except Exception as e:
            if self._stop_event.is_set():
                logger.warn("用户已手动停止任务，浏览器已安全释放。", "system")
                _save_account_status(
                    acc_id,
                    None,
                    gained=None,
                    extra_flags=extra_flags,
                    update_last_attempt=False,
                    max_daily_attempts=max_daily_attempts,
                )
                return None
            logger.error(f"执行流程异常: {e}", "system")
            record_attempt = (not explicit_single) and (date.today().isoformat() == run_start_date)
            _save_account_status(
                acc_id,
                end_snapshot,
                gained=None,
                error=str(e),
                extra_flags=extra_flags,
                increment_attempt=record_attempt,
                update_last_attempt=record_attempt,
                max_daily_attempts=max_daily_attempts,
            )
            return None
        finally:
            remaining_driver = self._take_active_driver(driver)
            if remaining_driver is not None:
                self._cleanup_driver(remaining_driver)
            if lock_acquired and browser_attempted and not is_profile_logging_in(prof_dir):
                release_profile_locks(prof_dir)
            p_lock.release()
            self._set_active_run(None, None, None)
            self._is_running = False
            final_msg = "已停止" if self._stop_event.is_set() else ("完成" if end_snapshot else "就绪")
            logger.set_progress(
                False,
                "idle",
                100 if (end_snapshot and not self._stop_event.is_set()) else 0,
                final_msg,
                acc_id,
            )
            self._run_lock.release()
            gc.collect()


orchestrator = RewardsOrchestrator()
