# -*- coding: utf-8 -*-
"""
In-app daily scheduler daemon and headless silent-run entrypoint.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Optional

from app.config import load_config
from app.engine.orchestrator import is_account_completed_today, load_account_status, orchestrator
from app.logger import logger


def _parse_hhmm(time_str: str) -> tuple[int, int]:
    try:
        parts = (time_str or "08:30").strip().replace(".", ":").split(":")
        return max(0, min(23, int(parts[0]))), max(0, min(59, int(parts[1])))
    except Exception:
        return 8, 30


def _quick_network_ok(timeout: float = 4.0) -> bool:
    try:
        import requests
        r = requests.head("https://www.bing.com", timeout=timeout, allow_redirects=True)
        return r.status_code in (200, 301, 302)
    except Exception:
        return False


def _should_run_account_now(account_id: str, sched_cfg: dict, force: bool = False) -> bool:
    if orchestrator.is_account_logging_in(account_id):
        return False
    if force:
        return True
    if is_account_completed_today(account_id):
        return False

    now = datetime.now()
    target_h, target_m = _parse_hhmm(sched_cfg.get("time", "08:30"))
    if (now.hour, now.minute) < (target_h, target_m):
        return False

    st = load_account_status(account_id)
    missing = st.get("missing_tasks") or []
    if (
        st.get("date") == now.date().isoformat()
        and st.get("mobile_geo_blocked")
        and missing
        and all(isinstance(t, str) and t.startswith("移动应用签到") for t in missing)
    ):
        return False

    last_attempt = st.get("last_attempt_at")
    if last_attempt:
        try:
            dt = datetime.strptime(last_attempt, "%Y-%m-%d %H:%M:%S")
            elapsed_min = (now - dt).total_seconds() / 60.0
            retry_min = max(10, int(sched_cfg.get("retry_interval_min", 60)))
            if elapsed_min < retry_min:
                return False
        except Exception:
            pass
    return True


def run_scheduled_cycle(force: bool = False, quiet_when_idle: bool = False) -> int:
    """Execute scheduled tasks for all enabled accounts whose daily tasks are not yet completed."""
    cfg = load_config()
    sched = cfg.get("schedule") or {}
    accounts = [a for a in (cfg.get("accounts") or []) if a.get("enabled", True)]

    pending_accounts = [a for a in accounts if _should_run_account_now(a["id"], sched, force=force)]
    if not pending_accounts:
        if not quiet_when_idle:
            logger.info("定时检查：今日启用账号均已完成或尚未到达设定时间。", "scheduler")
        return 0

    if not _quick_network_ok():
        logger.warn("定时检查：当前无法连通 Bing 服务器，等待下周期自动重试。", "scheduler")
        return 1

    for acc in pending_accounts:
        if orchestrator.is_running:
            logger.info("已有任务在执行中，跳过本轮定时触发。", "scheduler")
            break
        if orchestrator.is_account_logging_in(acc["id"]):
            logger.info(f"账号 【{acc.get('email', acc['id'])}】 正在手动登录，跳过本轮定时触发。", "scheduler")
            continue
        logger.info(f"定时调度触发账号 【{acc.get('email', acc['id'])}】 自动打卡...", "scheduler")
        orchestrator.run_pipeline(account_id=acc["id"], silent=True)

    return 0


class DailySchedulerDaemon:
    def __init__(self):
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="DailyScheduler", daemon=True)
        self._thread.start()
        logger.info("桌面端内置每日定时调度器已启动。", "scheduler")

    def stop(self):
        self._stop_event.set()

    def _loop(self):
        # Initial 8s grace delay on startup
        if self._stop_event.wait(8.0):
            return
        while not self._stop_event.is_set():
            try:
                cfg = load_config()
                if (cfg.get("schedule") or {}).get("enabled", True) and not orchestrator.is_running:
                    run_scheduled_cycle(force=False, quiet_when_idle=True)
            except Exception as e:
                logger.warn(f"定时调度循环异常: {e}", "scheduler")
            if self._stop_event.wait(30.0):
                break


scheduler_daemon = DailySchedulerDaemon()
