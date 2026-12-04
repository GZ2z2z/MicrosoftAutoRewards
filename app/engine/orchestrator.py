# -*- coding: utf-8 -*-
"""
Main execution orchestrator for Microsoft Rewards Desktop.
Coordinates single-account and multi-account runs, single-module runs,
interactive login, and truthful post-run real-time status verification.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.config import (
    get_account_by_id,
    get_snapshot_file,
    get_status_file,
    load_config,
    resolve_profile_dir,
)
from app.engine.browser import create_driver, is_profile_browser_running, release_profile_locks
from app.engine.claimer import claim_available_points
from app.engine.daily_tasks import run_daily_set, run_earn_daily_tasks
from app.engine.edge_browse import run_edge_30min_browsing
from app.engine.inspector import RewardsInspector
from app.engine.mobile_checkin import run_mobile_checkin
from app.engine.searcher import BingSearcher
from app.logger import logger
from app.models import DailySnapshot


class ProfileLock:
    """Per-account file lock preventing concurrent browser profile access."""

    def __init__(self, profile_dir: Path):
        self.lock_file = profile_dir / ".rewards_runner.lock"
        self._handle = None

    def acquire(self) -> bool:
        import sys
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            mode = "r+" if self.lock_file.exists() else "w+"
            self._handle = open(self.lock_file, mode)
            if sys.platform == "win32":
                import msvcrt
                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except Exception:
            if self._handle:
                try:
                    self._handle.close()
                except Exception:
                    pass
                self._handle = None
            return False

    def release(self):
        import sys
        if self._handle:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    self._handle.seek(0)
                    msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._handle, fcntl.LOCK_UN)
                self._handle.close()
            except Exception:
                pass
            self._handle = None
            try:
                self.lock_file.unlink(missing_ok=True)
            except Exception:
                pass


def load_account_status(account_id: str) -> Dict[str, Any]:
    sf = get_status_file(account_id)
    if sf.exists():
        try:
            return json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"date": "", "completed": False, "last_attempt_at": None, "last_error": None}


def load_cached_snapshot(account_id: str) -> Optional[Dict[str, Any]]:
    sf = get_snapshot_file(account_id)
    if sf.exists():
        try:
            return json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            pass
    return None


def is_account_completed_today(account_id: str) -> bool:
    st = load_account_status(account_id)
    return st.get("date") == date.today().isoformat() and bool(st.get("completed"))


def _save_account_status(
    account_id: str,
    snapshot: Optional[DailySnapshot],
    gained: int = 0,
    error: Optional[str] = None,
    extra_flags: Optional[Dict[str, Any]] = None,
):
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    today_str = date.today().isoformat()
    prev = load_account_status(account_id)
    payload: Dict[str, Any] = {
        "date": today_str,
        "completed": bool(snapshot and snapshot.all_completed),
        "completed_at": now_str if (snapshot and snapshot.all_completed) else None,
        "points": snapshot.total_points if snapshot else 0,
        "streak": snapshot.streak_days if snapshot else 0,
        "gained": gained,
        "missing_tasks": snapshot.missing_tasks if snapshot else [],
        "last_attempt_at": now_str,
        "last_error": error,
    }
    if prev.get("date") == today_str:
        for flag_key in ("punchcards_checked_date", "mobile_read_checked_date", "mobile_attempted_date", "mobile_geo_blocked"):
            if flag_key in prev and prev.get(flag_key) is not None:
                payload[flag_key] = prev[flag_key]
    if extra_flags:
        for k, v in extra_flags.items():
            if v is not None:
                payload[k] = v
    get_status_file(account_id).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


class RewardsOrchestrator:
    def __init__(self):
        self._run_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._is_running = False
        self._login_sessions: Dict[str, tuple[Path, float]] = {}
        self._login_lock = threading.Lock()

    def is_account_logging_in(self, account_id: Optional[str]) -> bool:
        """Return True while the user's manual Edge login window for this account is active."""
        if not account_id:
            return False
        with self._login_lock:
            entry = self._login_sessions.get(account_id)
        if not entry:
            return False
        prof_dir, launch_ts = entry
        if (time.time() - launch_ts) < 6.0:
            return True
        if is_profile_browser_running(prof_dir):
            return True
        with self._login_lock:
            cur = self._login_sessions.get(account_id)
            if cur and cur[1] == launch_ts:
                self._login_sessions.pop(account_id, None)
        return False

    @property
    def is_running(self) -> bool:
        return self._is_running

    def request_stop(self):
        self._stop_event.set()
        logger.warn("收到停止指令，正在安全收尾并释放浏览器...", "system")

    def inspect_account(self, account_id: Optional[str] = None, headless: Optional[bool] = None) -> Optional[Dict[str, Any]]:
        """Launch browser briefly to fetch real-time status snapshot across /dashboard & /earn."""
        if not self._run_lock.acquire(blocking=False):
            logger.warn("已有任务正在运行，请稍后再试。", "system")
            return None

        self._stop_event.clear()
        self._is_running = True
        cfg = load_config()
        account = get_account_by_id(cfg, account_id)
        if not account:
            self._is_running = False
            self._run_lock.release()
            return None

        acc_id = account["id"]
        if self.is_account_logging_in(acc_id):
            logger.warn(
                f"账号【{account.get('name') or acc_id}】正在手动登录中，已保护 Edge 窗口不被自动关闭；请在完成账号切换并手动关闭 Edge 后重试。",
                "auth",
            )
            self._is_running = False
            self._run_lock.release()
            return None

        prof_dir = resolve_profile_dir(account)
        p_lock = ProfileLock(prof_dir)
        driver = None
        try:
            if not p_lock.acquire():
                logger.warn(f"账号 {acc_id} 配置文件正被占用。", "system")
                return None

            logger.set_progress(True, "inspect", 15, f"正在实时检测 {account.get('email', acc_id)} 状态...", acc_id)
            use_headless = cfg["browser"].get("headless_for_tasks", True) if headless is None else headless
            mode = "headless" if use_headless else cfg["browser"].get("edge_browse_mode", "headless")
            driver = create_driver(prof_dir, mode=mode, engine=cfg["browser"].get("engine", "edge"))
            inspector = RewardsInspector(driver, account)
            if not inspector.is_logged_in(navigate=True):
                logger.warn("当前账号尚未登录微软 Rewards，请点击“登录账号”完成登录。", "auth")
                return None

            logger.set_progress(True, "inspect", 60, "正在读取每日活动、日常任务、搜索额度与打卡状态...", acc_id)
            snap = inspector.fetch_full_snapshot(save_cache=True)
            _save_account_status(acc_id, snap)
            edge_txt = f"{snap.edge_browse.current_min}/{snap.edge_browse.target_min} 分钟" if snap.edge_browse.available else "无此项"
            logger.success(
                f"实时检测完成 | 总积分: {snap.total_points} | 搜索: {snap.search.current}/{snap.search.max_points} | "
                f"日常: {snap.earn_daily_points_current}/{snap.earn_daily_points_max} | "
                f"移动签到: {snap.mobile_checkin.current}/{snap.mobile_checkin.target} | "
                f"Edge: {edge_txt}",
                "inspector",
            )
            return snap.to_dict()
        except Exception as e:
            logger.error(f"实时检测异常: {e}", "inspector")
            return None
        finally:
            if driver:
                try:
                    driver.quit()
                except Exception:
                    pass
            p_lock.release()
            self._is_running = False
            logger.set_progress(False, "idle", 0, "就绪", acc_id)
            self._run_lock.release()

    def login_account(self, account_id: Optional[str] = None) -> bool:
        """
        Launch a native detached Edge window pointed at this account's isolated profile_dir,
        opening edge://settings/profiles and https://rewards.bing.com/dashboard so the user
        can sign in cleanly without WebDriver automation banners or timeouts.
        """
        import os
        import subprocess
        import sys

        cfg = load_config()
        account = get_account_by_id(cfg, account_id)
        if not account:
            logger.warn("未找到指定账号配置。", "auth")
            return False

        acc_id = account["id"]
        if self.is_account_logging_in(acc_id):
            logger.info(
                f"【{account.get('name') or acc_id}】的 Edge 登录窗口正在开启中，请在浏览器内完成切换与登录后自行手动关闭窗口（程序不会自动关闭它）。",
                "auth",
            )
            return True

        prof_dir = resolve_profile_dir(account)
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
                subprocess.Popen(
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
                logger.error(f"启动 Edge 登录窗口失败: {e}", "auth")
                return False
            logger.success(
                f"已为【{account.get('name') or account['id']}】打开独立 Edge 登录窗口（不会自动关闭）：\n"
                "  1) 若自动登录了系统默认账号，请先在第一个标签页 (edge://settings/profiles) 点击注销；\n"
                f"  2) 在第二个标签页登录 {account.get('email') or '目标微软账号'}；\n"
                "  3) 登录完成后请自行手动关闭该 Edge 窗口，回到本软件点击「实时检测状态」即可。",
                "auth",
            )
            return True

        # Non-Windows fallback using Selenium visible mode
        driver = create_driver(prof_dir, mode="visible", engine="edge")
        driver.get("https://rewards.bing.com/dashboard")
        return True

    def run_pipeline(
        self,
        account_id: Optional[str] = None,
        modules: Optional[List[str]] = None,
        silent: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """
        Execute automated tasks (full suite or selected modules) and perform real-time
        post-verification of every task state.
        """
        if not self._run_lock.acquire(blocking=False):
            logger.warn("已有自动化任务在运行中，本次启动已跳过。", "system")
            return None

        self._stop_event.clear()
        self._is_running = True
        cfg = load_config()
        account = get_account_by_id(cfg, account_id)
        if not account:
            self._is_running = False
            self._run_lock.release()
            return None

        acc_id = account["id"]
        if self.is_account_logging_in(acc_id):
            logger.warn(
                f"账号【{account.get('name') or acc_id}】正在手动登录中，已保护 Edge 窗口不被自动关闭；请在完成账号切换并手动关闭 Edge 后重试。",
                "auth",
            )
            self._is_running = False
            self._run_lock.release()
            return None

        prof_dir = resolve_profile_dir(account)
        p_lock = ProfileLock(prof_dir)
        driver = None
        start_points = 0
        end_snapshot: Optional[DailySnapshot] = None
        extra_flags: Dict[str, Any] = {}

        try:
            if not p_lock.acquire():
                logger.warn("账号浏览器配置文件正在被另一个进程使用，本次跳过。", "system")
                return None

            t_cfg = cfg["tasks"]
            b_cfg = cfg["browser"]
            explicit_single = bool(modules)
            today_str = date.today().isoformat()
            prev_status = load_account_status(acc_id)
            if modules:
                run_set = set(modules)
            else:
                run_set = {k for k, v in t_cfg.items() if v}

            # Phase 1 runs lightweight headless unless user explicitly chose visible (and not silent)
            pref_mode = b_cfg.get("edge_browse_mode", "headless")
            phase1_mode = "visible" if (not silent and pref_mode == "visible") else "headless"

            logger.set_progress(True, "boot", 5, f"正在启动浏览器 ({account.get('email', acc_id)})...", acc_id)
            driver = create_driver(prof_dir, mode=phase1_mode, engine=b_cfg.get("engine", "edge"))
            inspector = RewardsInspector(driver, account)

            if not inspector.is_logged_in(navigate=True):
                if silent:
                    msg = f"账号 {account.get('email', acc_id)} 未登录，静默任务无法执行，请先在桌面端点击登录。"
                    logger.error(msg, "auth")
                    _save_account_status(acc_id, None, error=msg)
                    return None
                logger.info("检测到尚未登录，请在打开的浏览器窗口中登录微软账号...", "auth")
                if not inspector.wait_for_interactive_login(timeout_sec=240):
                    _save_account_status(acc_id, None, error="登录超时")
                    return None

            logger.set_progress(True, "pre_scan", 12, "正在实时扫描任务起始状态...", acc_id)
            pre_snap = inspector.fetch_full_snapshot(save_cache=True)
            start_points = pre_snap.total_points
            logger.info(
                f"任务前快照 | 积分: {pre_snap.total_points} | 连胜: {pre_snap.streak_days} 天 | "
                f"搜索: {pre_snap.search.current}/{pre_snap.search.max_points} | "
                f"待完成: {', '.join(pre_snap.missing_tasks) if pre_snap.missing_tasks else '无'}",
                "system",
            )

            did_work = False

            # 1. Daily Set
            if "daily_set" in run_set and not self._stop_event.is_set():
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
                    logger.set_progress(True, "daily_set", 24, "正在执行每日活动 (Daily Set)...", acc_id)
                    run_daily_set(driver, inspector, stop_event=self._stop_event)
                    did_work = True

            # 2. Earn Daily Tasks & Punch Cards
            if "earn_tasks" in run_set and not self._stop_event.is_set():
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
                    logger.set_progress(True, "earn_tasks", 38, "正在执行日常任务与周期打卡...", acc_id)
                    earn_res = run_earn_daily_tasks(driver, inspector, stop_event=self._stop_event)
                    if earn_res.get("executed", 0) > 0:
                        did_work = True
                    extra_flags["punchcards_checked_date"] = today_str

            # 3. Mobile App Check-in
            if "mobile_checkin" in run_set and not self._stop_event.is_set():
                mob_read_checked = (
                    prev_status.get("date") == today_str
                    and prev_status.get("mobile_read_checked_date") == today_str
                )
                mob_attempted_today = (
                    prev_status.get("date") == today_str
                    and prev_status.get("mobile_attempted_date") == today_str
                )
                if not explicit_single and pre_snap.mobile_checkin.completed and mob_read_checked:
                    logger.success(
                        f"移动应用每日签到与阅读任务已完成 ({pre_snap.mobile_checkin.current}/{pre_snap.mobile_checkin.target})，零开销跳过。",
                        "mobile",
                    )
                elif not explicit_single and mob_attempted_today and prev_status.get("mobile_geo_blocked"):
                    logger.info(
                        "今日已完成移动应用基础 DAPI 签到；连续打卡 (0/1) 受无代理 IP 区域限制今日已跳过重复探测。",
                        "mobile",
                    )
                else:
                    logger.set_progress(True, "mobile_checkin", 50, "正在执行移动应用每日签到...", acc_id)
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
                        driver,
                        inspector,
                        account,
                        stop_event=self._stop_event,
                        pre_tile=pre_mob_tile,
                        skip_read_to_earn=(mob_read_checked and not explicit_single),
                    )
                    if not mob_res.get("skipped"):
                        did_work = True
                    if mob_res.get("read_to_earn_checked"):
                        extra_flags["mobile_read_checked_date"] = today_str
                    extra_flags["mobile_attempted_date"] = today_str
                    extra_flags["mobile_geo_blocked"] = bool(mob_res.get("geo_blocked"))

            # 4. Bing PC Search (near end so task searches count first)
            if "bing_search" in run_set and not self._stop_event.is_set():
                sr_done = (
                    pre_snap.search.source == "points_breakdown"
                    and pre_snap.search.max_points > 0
                    and pre_snap.search.current >= pre_snap.search.max_points
                )
                if sr_done and not explicit_single:
                    logger.success(
                        f"必应桌面搜索已满额 ({pre_snap.search.current}/{pre_snap.search.max_points} 分)，零开销跳过。",
                        "search",
                    )
                else:
                    logger.set_progress(True, "bing_search", 66, "正在执行必应桌面搜索 (实时核验限额)...", acc_id)
                    searcher = BingSearcher(driver, inspector)
                    sr_res = searcher.perform_searches(
                        min_delay=float(b_cfg.get("min_search_delay", 8.0)),
                        max_delay=float(b_cfg.get("max_search_delay", 13.0)),
                        stop_event=self._stop_event,
                    )
                    if sr_res.get("searches_run", 0) > 0:
                        did_work = True

            # 5. Auto-Claim before Phase 2 if applicable
            if "auto_claim" in run_set and not self._stop_event.is_set():
                if pre_snap.claimable_points > 0 or did_work or explicit_single:
                    logger.set_progress(True, "auto_claim", 76, "正在检查并领取待入账积分...", acc_id)
                    claim_res = claim_available_points(driver, inspector)
                    if (claim_res or {}).get("claimed", 0) > 0 or (claim_res or {}).get("clicked", 0) > 0:
                        did_work = True

            # 6. Phase 2: Edge 30-min Browsing (uses non-focus-stealing background_window for real Edge telemetry)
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
                    if phase1_mode == "headless":
                        logger.info(
                            "检测到 Edge 30 分钟浏览尚未满额，正在切换至无打扰后台 Edge 窗口以保持官方浏览计时...",
                            "edge_browse",
                        )
                        try:
                            driver.quit()
                        except Exception:
                            pass
                        driver = None
                        release_profile_locks(prof_dir)
                        driver = create_driver(prof_dir, mode="background_window", engine=b_cfg.get("engine", "edge"))
                        inspector = RewardsInspector(driver, account)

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
                            True, "edge_browse", 80 + int(15 * (c / max(1, t))), f"Edge 浏览中: {c}/{t} 分钟", acc_id
                        ),
                        initial_tile=init_edge_tile,
                    )
                    did_work = True
                    if "auto_claim" in run_set and not self._stop_event.is_set():
                        claim_available_points(driver, inspector)

            # 7. Final Truthful Post-Verification Snapshot (skip extra reload when zero modules ran work)
            if did_work:
                logger.set_progress(True, "verify", 96, "正在实时核验所有任务最终完成状态...", acc_id)
                end_snapshot = inspector.fetch_full_snapshot(save_cache=True)
            else:
                logger.set_progress(True, "verify", 96, "所有已开启模块均为最新完成状态，复用起始快照。", acc_id)
                end_snapshot = pre_snap

            gained = max(0, end_snapshot.total_points - start_points)
            _save_account_status(acc_id, end_snapshot, gained=gained, extra_flags=extra_flags)

            if end_snapshot.all_completed:
                logger.success(
                    f"全套任务核验通过！总积分: {end_snapshot.total_points} (+{gained}) | 连胜: {end_snapshot.streak_days} 天",
                    "verify",
                )
            else:
                logger.warn(
                    f"本轮执行完毕，总积分: {end_snapshot.total_points} (+{gained}) | "
                    f"未达标项: {', '.join(end_snapshot.missing_tasks)}",
                    "verify",
                )

            return end_snapshot.to_dict()
        except Exception as e:
            logger.error(f"执行流程异常: {e}", "system")
            _save_account_status(acc_id, end_snapshot, error=str(e))
            return None
        finally:
            if driver:
                try:
                    driver.quit()
                except Exception:
                    pass
                release_profile_locks(prof_dir)
            p_lock.release()
            self._is_running = False
            logger.set_progress(False, "idle", 100 if end_snapshot else 0, "完成" if end_snapshot else "就绪", acc_id)
            self._run_lock.release()


orchestrator = RewardsOrchestrator()
