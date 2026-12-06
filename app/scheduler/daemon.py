# -*- coding: utf-8 -*-
"""
In-app daily scheduler daemon and headless silent-run entrypoint.
Includes anti-risk-control daily randomized start jitter, inter-account cooldown
gaps on shared IP, neutral TCP connectivity checks, offline retry backoff,
launch-time auto-run protection (auto_run_on_launch=False by default),
and instant cycle cancellation for the Stop button.
"""

from __future__ import annotations

import gc
import hashlib
import inspect
import json
import os
import random
import socket
import tempfile
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Optional

import app.config as app_config
from app.config import DATA_DIR, load_config
from app.engine.orchestrator import is_account_completed_today, load_account_status, orchestrator
from app.logger import logger

POLL_INTERVAL_SECONDS = 30.0
OFFLINE_BACKOFF_SECONDS = 300.0
MAX_DAILY_RUNS_PER_ACCOUNT = 2  # 1 initial run + at most 1 retry per day
_SLEEP_POLL_CHUNK_SECONDS = 0.2
_NETWORK_PROBES = (
    ("223.5.5.5", 443),
    ("119.29.29.29", 443),
    ("www.bing.com", 443),
)
_STATE_LOCK = threading.Lock()


def _parse_hhmm(time_str: str) -> tuple[int, int]:
    try:
        parts = (time_str or "08:30").strip().replace("：", ":").replace(".", ":").split(":")
        return max(0, min(23, int(parts[0]))), max(0, min(59, int(parts[1])))
    except Exception:
        return 8, 30


def _safe_int(val: Any, default: int, low: int, high: int) -> int:
    try:
        if val is None or isinstance(val, bool):
            return default
        parsed = int(val)
        return max(low, min(high, parsed))
    except Exception:
        return default


def _get_schedule_state_file() -> Path:
    data_dir = getattr(app_config, "DATA_DIR", DATA_DIR)
    return Path(data_dir) / "schedule_state.json"


def _write_json_atomic(path: Path, data: Dict[str, Any]) -> None:
    atomic_fn = getattr(app_config, "atomic_write_json", None)
    if callable(atomic_fn):
        atomic_fn(path, data)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def get_daily_jitter_minutes(sched_cfg: dict, today: Optional[date] = None) -> int:
    """
    Return a stable-per-day randomized start jitter in [0, random_jitter_min].
    Persisted in data/schedule_state.json so all checks on the same date agree.
    """
    max_jitter = _safe_int((sched_cfg or {}).get("random_jitter_min", 30), 30, 0, 180)
    if max_jitter <= 0:
        return 0

    target_date = today or date.today()
    today_str = target_date.isoformat()
    base_h, base_m = _parse_hhmm((sched_cfg or {}).get("time", "08:30"))
    state_file = _get_schedule_state_file()

    with _STATE_LOCK:
        lock_fn = getattr(app_config, "file_lock", None)
        lock_ctx = lock_fn(state_file.with_name(".schedule_state.lock"), timeout=3.0) if callable(lock_fn) else None
        if lock_ctx is not None:
            lock_ctx.__enter__()
        try:
            if state_file.exists():
                try:
                    raw = json.loads(state_file.read_text(encoding="utf-8"))
                    if (
                        isinstance(raw, dict)
                        and raw.get("date") == today_str
                        and raw.get("max_jitter_min") == max_jitter
                        and isinstance(raw.get("jitter_min"), int)
                        and 0 <= raw["jitter_min"] <= max_jitter
                    ):
                        return raw["jitter_min"]
                except Exception:
                    pass

            jitter_min = random.randint(0, max_jitter)
            eff_total = min(23 * 60 + 59, base_h * 60 + base_m + jitter_min)
            payload = {
                "date": today_str,
                "base_time": f"{base_h:02d}:{base_m:02d}",
                "max_jitter_min": max_jitter,
                "jitter_min": jitter_min,
                "effective_time": f"{eff_total // 60:02d}:{eff_total % 60:02d}",
            }
            try:
                _write_json_atomic(state_file, payload)
                return jitter_min
            except Exception:
                # Read-only fallback: deterministic per date so repeated polls remain stable
                digest = hashlib.sha256(f"{today_str}:{max_jitter}".encode("utf-8")).digest()
                return int.from_bytes(digest[:4], "big") % (max_jitter + 1)
        finally:
            if lock_ctx is not None:
                lock_ctx.__exit__(None, None, None)


def get_effective_start_time(sched_cfg: dict, today: Optional[date] = None) -> tuple[int, int]:
    """Return today's (hour, minute) start threshold after applying daily jitter."""
    base_h, base_m = _parse_hhmm((sched_cfg or {}).get("time", "08:30"))
    jitter = get_daily_jitter_minutes(sched_cfg, today=today)
    eff_total = min(23 * 60 + 59, base_h * 60 + base_m + jitter)
    return eff_total // 60, eff_total % 60


def _quick_network_ok(timeout: float = 3.0) -> bool:
    """Neutral TCP connectivity check (avoids leaking python-requests UA to Bing)."""
    for host, port in _NETWORK_PROBES:
        try:
            with socket.create_connection((host, port), timeout=timeout):
                return True
        except OSError:
            continue
    return False


def _is_stopped(stop_event: Optional[threading.Event] = None) -> bool:
    if stop_event is not None and stop_event.is_set():
        return True
    if scheduler_daemon._cycle_cancel_event.is_set():
        return True
    orch_stop = getattr(orchestrator, "_stop_event", None)
    if orch_stop is not None and orch_stop.is_set():
        return True
    is_stop_req = getattr(orchestrator, "is_stop_requested", None)
    if callable(is_stop_req):
        try:
            if is_stop_req():
                return True
        except Exception:
            pass
    return False


def _sleep_interruptible(total_seconds: float, stop_event: Optional[threading.Event] = None) -> bool:
    """
    Sleep up to total_seconds in short chunks checking stop_event,
    scheduler_daemon._cycle_cancel_event, and orchestrator._stop_event.
    Returns True if interrupted early by stop, False if full duration elapsed.
    """
    if total_seconds <= 0:
        return _is_stopped(stop_event)
    deadline = time.monotonic() + float(total_seconds)
    while True:
        if _is_stopped(stop_event):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        chunk = min(_SLEEP_POLL_CHUNK_SECONDS, remaining)
        if stop_event is not None:
            if stop_event.wait(chunk):
                return True
        else:
            if scheduler_daemon._cycle_cancel_event.wait(chunk):
                return True


def _should_run_account_now(
    account_id: str,
    sched_cfg: dict,
    force: bool = False,
    retry_only: bool = False,
    now: Optional[datetime] = None,
) -> bool:
    if orchestrator.is_account_logging_in(account_id):
        return False
    if force:
        return True

    cur = now or datetime.now()
    today_str = cur.date().isoformat()
    st = load_account_status(account_id)
    is_today_status = st.get("date") == today_str

    if now is None:
        if is_account_completed_today(account_id):
            return False
    elif is_today_status and bool(st.get("completed")):
        return False

    eff_h, eff_m = get_effective_start_time(sched_cfg, today=cur.date())
    if (cur.hour, cur.minute) < (eff_h, eff_m):
        return False

    max_attempts = _safe_int(
        sched_cfg.get("max_daily_attempts", MAX_DAILY_RUNS_PER_ACCOUNT),
        MAX_DAILY_RUNS_PER_ACCOUNT,
        1,
        10,
    )
    attempts = _safe_int(st.get("daily_attempts", 0), 0, 0, 100) if is_today_status else 0
    if is_today_status and attempts >= max_attempts:
        return False

    # Under launch protection (auto_run_on_launch=False after scheduled time), skip
    # accounts that have not done their initial run yet (daily_attempts == 0), while
    # still allowing cooldown-ready retry runs (daily_attempts >= 1).
    if retry_only and (not is_today_status or attempts < 1):
        return False

    missing = st.get("missing_tasks") or []
    if (
        is_today_status
        and st.get("mobile_geo_blocked")
        and missing
        and all(isinstance(t, str) and t.startswith("移动应用签到") for t in missing)
    ):
        return False

    last_attempt = st.get("last_attempt_at")
    if is_today_status and attempts > 0 and last_attempt:
        try:
            dt = datetime.strptime(last_attempt, "%Y-%m-%d %H:%M:%S")
            elapsed_min = (cur - dt).total_seconds() / 60.0
            retry_min = _safe_int(sched_cfg.get("retry_interval_min", 60), 60, 10, 1440)
            if elapsed_min < retry_min:
                return False
        except Exception:
            if retry_only:
                return False
    elif retry_only:
        return False
    return True


def _run_pipeline_accepts_force(fn: Any) -> bool:
    side_effect = getattr(fn, "side_effect", None)
    target = side_effect if callable(side_effect) else fn
    try:
        sig = inspect.signature(target)
        return "force" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        return True


def run_scheduled_cycle(
    force: bool = False,
    quiet_when_idle: bool = False,
    stop_event: Optional[threading.Event] = None,
    retry_only: bool = False,
    now: Optional[datetime] = None,
) -> int:
    """
    Execute scheduled tasks for all enabled accounts whose daily tasks are not yet completed.
    Applies randomized inter-account cooldown gaps on shared IP and honors stop_event
    and scheduler_daemon.cancel_active_cycle() immediately.
    When `retry_only=True`, only accounts that have already attempted once today
    (`daily_attempts >= 1`) and whose retry cooldown has elapsed are eligible.
    Returns 0 on normal completion/idle, 1 on network unavailability.
    """
    cfg = load_config()
    sched = cfg.get("schedule") or {}

    if not force and not sched.get("enabled", True):
        if not quiet_when_idle:
            logger.info("定时检查：每日定时调度已关闭，本次跳过。", "scheduler")
        return 0

    if stop_event is not None and stop_event.is_set():
        return 0

    accounts = [a for a in (cfg.get("accounts") or []) if a.get("enabled", True)]
    pending_accounts = [
        a
        for a in accounts
        if _should_run_account_now(a["id"], sched, force=force, retry_only=retry_only, now=now)
    ]
    if not pending_accounts:
        if not quiet_when_idle:
            today_str = (now.date() if now is not None else date.today()).isoformat()
            max_attempts = _safe_int(
                sched.get("max_daily_attempts", MAX_DAILY_RUNS_PER_ACCOUNT),
                MAX_DAILY_RUNS_PER_ACCOUNT,
                1,
                10,
            )
            capped = []
            for a in accounts:
                st = load_account_status(a["id"])
                if (
                    st.get("date") == today_str
                    and not bool(st.get("completed"))
                    and _safe_int(st.get("daily_attempts", 0), 0, 0, 100) >= max_attempts
                ):
                    capped.append(a.get("email") or a["id"])
            if capped:
                logger.info(
                    f"定时检查：账号 {', '.join(capped)} 今日已达最大运行次数 ({max_attempts}/{max_attempts}，含 1 次补跑) 仍未完成，当天已禁止继续自动运行。",
                    "scheduler",
                )
            else:
                logger.info("定时检查：今日启用账号均已完成或尚未到达设定时间。", "scheduler")
        return 0

    if not _quick_network_ok():
        logger.warn("定时检查：当前无法连通外网服务器，将在退避 5 分钟后自动重试。", "scheduler")
        return 1

    gap_min = _safe_int(sched.get("account_gap_min", 8), 8, 0, 120)
    gap_max = _safe_int(sched.get("account_gap_max", 20), 20, gap_min, 180)
    executed_count = 0

    scheduler_daemon._begin_cycle()
    try:
        for acc in pending_accounts:
            if _is_stopped(stop_event):
                logger.info("定时调度收到停止信号，中止后续账号队列。", "scheduler")
                break
            if orchestrator.is_running:
                logger.info("已有任务在执行中，跳过本轮定时触发。", "scheduler")
                break
            if orchestrator.is_account_logging_in(acc["id"]):
                logger.info(f"账号 【{acc.get('email', acc['id'])}】 正在手动登录，跳过本轮定时触发。", "scheduler")
                continue

            acc_label = acc.get("name") or acc.get("email") or acc["id"]
            if executed_count > 0 and gap_max > 0:
                wait_sec = random.randint(gap_min * 60, gap_max * 60)
                if wait_sec > 0:
                    mins, secs = divmod(wait_sec, 60)
                    logger.info(
                        f"多账号同 IP 防风控冷却：随机等待 {mins} 分 {secs} 秒后再执行下一账号 【{acc.get('email', acc['id'])}】...",
                        "scheduler",
                    )
                    scheduler_daemon._set_cycle_state(
                        active=True,
                        waiting=True,
                        detail=f"多账号同 IP 冷却等待 ({mins}分{secs}秒) → {acc_label}",
                        account_id=acc["id"],
                    )
                    if _sleep_interruptible(wait_sec, stop_event=stop_event):
                        logger.info("收到停止信号，已提前结束多账号冷却等待。", "scheduler")
                        break
                    scheduler_daemon._set_cycle_state(
                        active=True,
                        waiting=False,
                        detail=f"准备执行账号 {acc_label}...",
                        account_id=acc["id"],
                    )
                    if orchestrator.is_running:
                        logger.info("冷却结束后检测到已有任务运行，跳过后续账号。", "scheduler")
                        break
                    if orchestrator.is_account_logging_in(acc["id"]):
                        logger.info(f"账号 【{acc.get('email', acc['id'])}】 正在手动登录，跳过执行。", "scheduler")
                        continue

            scheduler_daemon._set_cycle_state(
                active=True,
                waiting=False,
                detail=f"定时执行账号 {acc_label}...",
                account_id=acc["id"],
            )
            if retry_only:
                logger.info(
                    f"定时调度（启动保护模式）接管冷却到期的补跑账号 【{acc.get('email', acc['id'])}】...",
                    "scheduler",
                )
            else:
                logger.info(f"定时调度触发账号 【{acc.get('email', acc['id'])}】 自动打卡...", "scheduler")
            if hasattr(orchestrator, "_last_run_skipped"):
                orchestrator._last_run_skipped = False
            run_kwargs: Dict[str, Any] = {"account_id": acc["id"], "silent": True}
            if force and _run_pipeline_accepts_force(orchestrator.run_pipeline):
                run_kwargs["force"] = True
            run_res = orchestrator.run_pipeline(**run_kwargs)
            if run_res is not None or not getattr(orchestrator, "_last_run_skipped", False):
                executed_count += 1
            gc.collect()

            was_stopped_fn = getattr(orchestrator, "was_manually_stopped", None)
            manually_stopped = bool(was_stopped_fn()) if callable(was_stopped_fn) else False
            if manually_stopped or _is_stopped(stop_event):
                logger.info("定时调度检测到停止请求，结束本轮调度。", "scheduler")
                break
    finally:
        scheduler_daemon._end_cycle()
        gc.collect()

    return 0


class DailySchedulerDaemon:
    def __init__(self):
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._cycle_cancel_event = threading.Event()
        self._cycle_state_lock = threading.Lock()
        self._cycle_active = False
        self._cycle_waiting = False
        self._cycle_detail = ""
        self._cycle_account_id = ""
        self._launch_skipped_date: Optional[str] = None
        self._manual_cancel_date: Optional[str] = None
        self._thread: Optional[threading.Thread] = None

    def _begin_cycle(self) -> None:
        with self._cycle_state_lock:
            self._cycle_cancel_event.clear()
            self._cycle_active = True
            self._cycle_waiting = False
            self._cycle_detail = "定时调度队列运行中..."
            self._cycle_account_id = ""

    def _set_cycle_state(
        self,
        active: bool,
        waiting: bool = False,
        detail: str = "",
        account_id: str = "",
    ) -> None:
        with self._cycle_state_lock:
            self._cycle_active = active
            self._cycle_waiting = waiting
            self._cycle_detail = detail
            self._cycle_account_id = account_id

    def _end_cycle(self) -> None:
        with self._cycle_state_lock:
            self._cycle_active = False
            self._cycle_waiting = False
            self._cycle_detail = ""
            self._cycle_account_id = ""
            self._cycle_cancel_event.clear()

    def is_cycle_active(self) -> bool:
        with self._cycle_state_lock:
            return self._cycle_active

    def get_cycle_progress(self) -> Optional[Dict[str, Any]]:
        """Return progress payload when a scheduled multi-account cycle/gap is active."""
        with self._cycle_state_lock:
            if not self._cycle_active:
                return None
            return {
                "running": True,
                "stage": "scheduler_wait" if self._cycle_waiting else "scheduler",
                "percent": 0,
                "detail": self._cycle_detail or "定时调度队列运行中...",
                "account_id": self._cycle_account_id,
            }

    def cancel_active_cycle(self) -> bool:
        """
        Immediately cancel any active scheduled cycle or inter-account cooldown gap,
        and suppress automatic daemon re-triggering for the remainder of today's cycle.
        """
        with self._cycle_state_lock:
            was_active = self._cycle_active
            self._cycle_cancel_event.set()
            self._manual_cancel_date = date.today().isoformat()
            if self._cycle_active:
                self._cycle_detail = "正在停止定时任务队列..."
            return was_active

    def _evaluate_launch_skip(
        self,
        sched_cfg: Optional[Dict[str, Any]],
        now: Optional[datetime] = None,
    ) -> bool:
        """
        When auto_run_on_launch is False (default) and the GUI launches after today's
        effective scheduled time has already passed, mark today as launch-skipped so
        opening the app stays idle instead of auto-starting a catch-up run.
        """
        cur = now or datetime.now()
        sched = sched_cfg or {}
        if bool(sched.get("auto_run_on_launch", False)):
            self._launch_skipped_date = None
            return False
        eff_h, eff_m = get_effective_start_time(sched, today=cur.date())
        if (cur.hour, cur.minute) >= (eff_h, eff_m):
            self._launch_skipped_date = cur.date().isoformat()
            return True
        self._launch_skipped_date = None
        return False

    def is_manually_canceled_today(self, now: Optional[datetime] = None) -> bool:
        """Return True when the user manually clicked Stop today (skips all auto runs until tomorrow)."""
        cur = now or datetime.now()
        today_str = cur.date().isoformat()
        with self._cycle_state_lock:
            if self._manual_cancel_date:
                if self._manual_cancel_date != today_str:
                    self._manual_cancel_date = None
                    return False
                return True
        return False

    def is_launch_skip_active(
        self,
        sched_cfg: Optional[Dict[str, Any]],
        now: Optional[datetime] = None,
    ) -> bool:
        """
        Return True when launch-time protection is active today (`auto_run_on_launch=False`
        and GUI launched past today's effective start time). Under launch protection, accounts
        that haven't had their initial run (`daily_attempts == 0`) are skipped while cooldown-ready
        retry accounts (`daily_attempts >= 1`) are still automatically taken over.
        """
        cur = now or datetime.now()
        today_str = cur.date().isoformat()
        sched = sched_cfg or {}

        if self._launch_skipped_date:
            if self._launch_skipped_date != today_str:
                self._launch_skipped_date = None
            elif bool(sched.get("auto_run_on_launch", False)):
                self._launch_skipped_date = None
            else:
                eff_h, eff_m = get_effective_start_time(sched, today=cur.date())
                if (cur.hour, cur.minute) < (eff_h, eff_m):
                    # User changed schedule time to a future slot later today
                    self._launch_skipped_date = None
                else:
                    return True

        return False

    def should_skip_scheduled_tick(
        self,
        sched_cfg: Optional[Dict[str, Any]],
        now: Optional[datetime] = None,
    ) -> bool:
        """Return True when the daemon tick has launch-skip or manual-cancel protection active."""
        cur = now or datetime.now()
        if self.is_manually_canceled_today(now=cur):
            return True
        if self.is_launch_skip_active(sched_cfg, now=cur):
            return True
        return False

    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._cycle_cancel_event.clear()
            with self._cycle_state_lock:
                self._manual_cancel_date = None
            cfg = load_config()
            sched = cfg.get("schedule") or {}
            launch_skipped = self._evaluate_launch_skip(sched)
            self._thread = threading.Thread(target=self._loop, name="DailyScheduler", daemon=True)
            self._thread.start()
        if launch_skipped:
            logger.info(
                "桌面端内置定时调度器已就绪（今日计划时间已过，启动保护已跳过尚未首跑的账号，但仍会自动接管冷却到期的补跑任务；如需立即运行全部请点击“开始全套任务”）。",
                "scheduler",
            )
        else:
            logger.info("桌面端内置每日定时调度器已启动。", "scheduler")

    def stop(self):
        with self._lock:
            self._stop_event.set()
            self._cycle_cancel_event.set()
            thread = self._thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def _check_and_run(
        self,
        cfg: Optional[Dict[str, Any]] = None,
        now: Optional[datetime] = None,
    ) -> int:
        """
        Execute one scheduler daemon tick:
        - Manual cancel today -> skip ALL accounts (initial and retry).
        - Launch protection active -> skip initial-run accounts (daily_attempts == 0),
          but still run cooldown-ready retry accounts (daily_attempts >= 1) so GUI and
          Windows Task Scheduler never deadlock.
        - Otherwise -> run all eligible accounts.
        """
        cur_cfg = cfg if cfg is not None else load_config()
        sched = cur_cfg.get("schedule") or {}
        if not sched.get("enabled", True) or orchestrator.is_running:
            return 0
        if self.is_manually_canceled_today(now=now):
            return 0
        retry_only = self.is_launch_skip_active(sched, now=now)
        run_kwargs: Dict[str, Any] = {
            "force": False,
            "quiet_when_idle": True,
            "stop_event": self._stop_event,
            "retry_only": retry_only,
        }
        if now is not None:
            run_kwargs["now"] = now
        return run_scheduled_cycle(**run_kwargs)

    def _loop(self):
        # Initial 8s grace delay on startup
        if self._stop_event.wait(8.0):
            return
        while not self._stop_event.is_set():
            wait_sec = POLL_INTERVAL_SECONDS
            try:
                code = self._check_and_run()
                if code == 1:
                    wait_sec = OFFLINE_BACKOFF_SECONDS
            except Exception as e:
                logger.warn(f"定时调度循环异常: {e}", "scheduler")
            if self._stop_event.wait(wait_sec):
                break


scheduler_daemon = DailySchedulerDaemon()
