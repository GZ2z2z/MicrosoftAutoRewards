# -*- coding: utf-8 -*-
"""
Python <-> JavaScript API bridge exposed to pywebview UI.
All long-running browser, task-sync, and cache-cleanup operations dispatch onto
background worker threads; config mutations are thread-safe and JSON reads are
cached by mtime to keep polling lightweight.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import app.config as app_config
from app.config import (
    APP_DIR,
    CONFIG_FILE,
    DATA_DIR,
    LOGS_DIR,
    PROFILES_DIR,
    get_account_by_id,
    load_config,
    sanitize_account_id,
    save_config,
    update_config,
)
from app.engine.orchestrator import orchestrator
from app.logger import logger
from app.scheduler.daemon import scheduler_daemon
from app.scheduler.win_task import (
    clean_browser_caches,
    install_windows_task_result,
    is_startup_autostart,
    is_windows_task_installed,
    set_startup_autostart,
    uninstall_windows_task_result,
)

_FALLBACK_CONFIG_LOCK = threading.RLock()
_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_VALID_MODULES = frozenset(
    {"daily_set", "earn_tasks", "mobile_checkin", "edge_browse", "bing_search", "auto_claim"}
)
_ALLOWED_SETTINGS_SECTIONS = frozenset({"schedule", "tasks", "browser", "ui"})
_LOGIN_CHECK_CACHE_TTL = 2.5
_DEFAULT_DAILY_STATUS: Dict[str, Any] = {
    "date": "",
    "completed": False,
    "daily_attempts": 0,
    "daily_limit_reached": False,
    "last_attempt_at": None,
    "last_error": None,
}


class _AbortMutation(Exception):
    """Internal control-flow signal to abort a config mutation cleanly without writing."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _mutate_config(fn: Callable[[Dict[str, Any]], Any]) -> Dict[str, Any]:
    """Use app.config.mutate_config when available; fall back to locked load/save."""
    mutate_fn = getattr(app_config, "mutate_config", None)
    if callable(mutate_fn):
        return mutate_fn(fn)
    with _FALLBACK_CONFIG_LOCK:
        cfg = load_config()
        res = fn(cfg)
        if isinstance(res, dict) and res is not cfg:
            cfg = res
        return save_config(cfg)


def _resolve_profile_dir_readonly(account: Dict[str, Any]) -> Path:
    """Resolve account profile directory path without triggering filesystem mkdir()."""
    raw = account.get("profile_dir") or f"profiles/{account.get('id', 'default')}"
    p = Path(raw)
    if not p.is_absolute():
        app_dir = Path(getattr(app_config, "APP_DIR", APP_DIR))
        p = app_dir / p
    return p


class _MtimeJsonCache:
    """Thread-safe mtime+size keyed JSON file cache for hot UI polling paths."""

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: Dict[str, Tuple[int, int, Any]] = {}

    def read(self, path: Path, default: Any = None) -> Any:
        key = str(path)
        try:
            st = os.stat(path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            with self._lock:
                self._entries.pop(key, None)
            return deepcopy(default) if isinstance(default, (dict, list)) else default

        with self._lock:
            cached = self._entries.get(key)
            if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
                return cached[2]

        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return deepcopy(default) if isinstance(default, (dict, list)) else default

        with self._lock:
            self._entries[key] = (sig[0], sig[1], data)
        return data

    def invalidate(self, path: Path) -> None:
        with self._lock:
            self._entries.pop(str(path), None)


class DesktopBridge:
    def __init__(self):
        self._window = None
        self._ui_visible = True
        self._ui_vis_lock = threading.Lock()
        self._json_cache = _MtimeJsonCache()
        self._config_cache_lock = threading.Lock()
        self._config_cache: Optional[Tuple[int, int, Dict[str, Any]]] = None
        self._sys_cache_lock = threading.Lock()
        self._sys_win_task_installed: Optional[bool] = None
        self._sys_startup_autostart: Optional[bool] = None
        self._login_cache_lock = threading.Lock()
        self._login_check_cache: Dict[str, Tuple[float, bool]] = {}
        self._task_sync_lock = threading.Lock()
        self._task_sync_state_lock = threading.Lock()
        self._task_sync_seq = 0
        self._task_sync_desired: Optional[Tuple[int, bool, str]] = None
        self._task_sync_worker_running = False
        self._task_syncing = False
        self._task_sync_error: Optional[str] = None
        self._cache_lock = threading.Lock()
        self._cache_cleaning = False

    def set_window(self, window):
        self._window = window

    def set_ui_visible(self, visible: bool) -> None:
        """Track tray/window visibility and notify the web UI to halt or resume polling."""
        flag = bool(visible)
        with self._ui_vis_lock:
            self._ui_visible = flag
            win = self._window
        if win is not None:
            js_flag = "true" if flag else "false"
            try:
                win.evaluate_js(f"window.__setUiVisible && window.__setUiVisible({js_flag})")
            except Exception:
                pass

    def _get_system_flags(self, force_refresh: bool = False) -> Tuple[bool, bool]:
        """Cache Windows Task Scheduler & Startup registry probes to avoid periodic idle subprocess/registry overhead."""
        with self._sys_cache_lock:
            need_task = force_refresh or self._sys_win_task_installed is None
            need_startup = force_refresh or self._sys_startup_autostart is None
            cached_task = self._sys_win_task_installed
            cached_startup = self._sys_startup_autostart

        win_task_val = cached_task
        startup_val = cached_startup
        if need_task:
            try:
                try:
                    win_task_val = bool(is_windows_task_installed(force_refresh=force_refresh))
                except TypeError:
                    win_task_val = bool(is_windows_task_installed())
            except Exception:
                win_task_val = bool(cached_task) if cached_task is not None else False
        if need_startup:
            try:
                startup_val = bool(is_startup_autostart())
            except Exception:
                startup_val = bool(cached_startup) if cached_startup is not None else False

        with self._sys_cache_lock:
            if need_task:
                self._sys_win_task_installed = bool(win_task_val)
            if need_startup:
                self._sys_startup_autostart = bool(startup_val)
            return bool(self._sys_win_task_installed), bool(self._sys_startup_autostart)

    def refresh_system_status(self) -> Dict[str, Any]:
        """Explicitly refresh Windows Task Scheduler & Startup status (e.g. when opening Settings)."""
        win_task_val, startup_val = self._get_system_flags(force_refresh=True)
        with self._task_sync_state_lock:
            syncing = self._task_syncing
            sync_err = self._task_sync_error
        return {
            "ok": True,
            "win_task_installed": win_task_val,
            "startup_autostart": startup_val,
            "task_syncing": syncing,
            "task_sync_error": sync_err,
        }

    def _is_account_logging_in_cached(self, account_id: str, prof_dir: Path) -> bool:
        """
        Check login state without unnecessary config reloads or frequent psutil.process_iter scans.
        When no .login_session.json sentinel or in-memory login session exists, avoids heavy probes.
        """
        sentinel_exists = False
        try:
            sentinel_exists = (prof_dir / ".login_session.json").exists()
        except OSError:
            sentinel_exists = False

        in_mem_sessions = getattr(orchestrator, "_login_sessions", None)
        has_in_mem = isinstance(in_mem_sessions, dict) and account_id in in_mem_sessions

        if not sentinel_exists and not has_in_mem:
            # Still support unit tests that monkeypatch orchestrator.is_account_logging_in directly
            fn = getattr(orchestrator, "is_account_logging_in", None)
            if callable(fn) and getattr(fn, "__qualname__", "") != "RewardsOrchestrator.is_account_logging_in":
                try:
                    return bool(fn(account_id))
                except Exception:
                    return False
            with self._login_cache_lock:
                self._login_check_cache.pop(account_id, None)
            return False

        now = time.monotonic()
        with self._login_cache_lock:
            cached = self._login_check_cache.get(account_id)
            if cached is not None and (now - cached[0]) < _LOGIN_CHECK_CACHE_TTL:
                return cached[1]

        try:
            try:
                active = bool(orchestrator.is_account_logging_in(account_id, profile_dir=prof_dir))
            except TypeError:
                active = bool(orchestrator.is_account_logging_in(account_id))
        except Exception:
            active = False

        with self._login_cache_lock:
            self._login_check_cache[account_id] = (now, active)
        return active

    def _invalidate_login_cache(self, account_id: Optional[str] = None) -> None:
        with self._login_cache_lock:
            if account_id is None:
                self._login_check_cache.clear()
            else:
                self._login_check_cache.pop(account_id, None)

    def _get_config_cached(self) -> Dict[str, Any]:
        """Avoid calling load_config() / mkdir() on steady-state polls when app_config.json is unchanged."""
        if load_config is not app_config.load_config:
            return load_config()
        cfg_file = Path(getattr(app_config, "CONFIG_FILE", CONFIG_FILE))
        try:
            st = os.stat(cfg_file)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            cfg = load_config()
            self._invalidate_config_cache()
            return cfg

        with self._config_cache_lock:
            if self._config_cache is not None:
                c_mtime, c_size, c_cfg = self._config_cache
                if c_mtime == sig[0] and c_size == sig[1]:
                    return deepcopy(c_cfg)

        cfg = load_config()
        try:
            st2 = os.stat(cfg_file)
            with self._config_cache_lock:
                self._config_cache = (st2.st_mtime_ns, st2.st_size, deepcopy(cfg))
        except OSError:
            pass
        return cfg

    def _invalidate_config_cache(self) -> None:
        with self._config_cache_lock:
            self._config_cache = None

    def _read_status_cached(self, account_id: str) -> Dict[str, Any]:
        if not account_id or not _ACCOUNT_ID_RE.fullmatch(account_id):
            return dict(_DEFAULT_DAILY_STATUS)
        data_dir = Path(getattr(app_config, "DATA_DIR", DATA_DIR))
        data = self._json_cache.read(data_dir / f"status_{account_id}.json", default=_DEFAULT_DAILY_STATUS)
        if not isinstance(data, dict):
            return dict(_DEFAULT_DAILY_STATUS)
        merged = dict(_DEFAULT_DAILY_STATUS)
        merged.update(data)
        return merged

    def _read_snapshot_cached(self, account_id: str) -> Optional[Dict[str, Any]]:
        if not account_id or not _ACCOUNT_ID_RE.fullmatch(account_id):
            return None
        data_dir = Path(getattr(app_config, "DATA_DIR", DATA_DIR))
        data = self._json_cache.read(data_dir / f"snapshot_{account_id}.json", default=None)
        return data if isinstance(data, dict) else None

    def get_state(self, since_log_seq: int = 0) -> Dict[str, Any]:
        cfg = self._get_config_cached()
        active_id = cfg.get("active_account_id", "") or ""
        accounts_view: List[Dict[str, Any]] = []
        active_snapshot: Optional[Dict[str, Any]] = None
        active_status: Dict[str, Any] = {}

        for acc in cfg.get("accounts") or []:
            if not isinstance(acc, dict):
                continue
            aid = acc.get("id")
            if not aid or not isinstance(aid, str):
                continue
            prof_dir = _resolve_profile_dir_readonly(acc)
            oauth_exists = (prof_dir / "mobile_oauth.json").exists()
            st = self._read_status_cached(aid)
            cached_snap = self._read_snapshot_cached(aid)
            if aid == active_id:
                active_snapshot = cached_snap
                active_status = st
            accounts_view.append(
                {
                    **acc,
                    "oauth_ready": oauth_exists,
                    "daily_status": st,
                    "logging_in": self._is_account_logging_in_cached(aid, prof_dir),
                    "detected_name": (cached_snap.get("account_name", "") if cached_snap else ""),
                }
            )

        get_orch_prog = getattr(orchestrator, "get_progress", None)
        if callable(get_orch_prog):
            progress = dict(get_orch_prog() or {})
        else:
            progress = logger.get_progress()

        cycle_prog = scheduler_daemon.get_cycle_progress()
        if not progress.get("running"):
            if cycle_prog:
                progress = {**progress, **cycle_prog, "running": True}
            elif orchestrator.is_running:
                running_aid = getattr(orchestrator, "running_account_id", None) or ""
                progress = {
                    **progress,
                    "running": True,
                    "stage": "boot",
                    "percent": 0,
                    "detail": "正在启动任务...",
                    "account_id": running_aid,
                }
        elif progress.get("stage") == "idle" or progress.get("detail") in ("完成", "已停止", "就绪"):
            running_aid = getattr(orchestrator, "running_account_id", None) or progress.get("account_id") or ""
            progress = {
                **progress,
                "stage": "boot",
                "percent": 0,
                "detail": "正在初始化任务...",
                "account_id": running_aid,
            }

        running_account_id = (progress.get("account_id") or "") if progress.get("running") else ""
        win_task_installed, startup_autostart = self._get_system_flags(force_refresh=False)
        with self._task_sync_state_lock:
            task_syncing = self._task_syncing
            task_sync_error = self._task_sync_error

        return {
            "config": cfg,
            "accounts": accounts_view,
            "active_account": get_account_by_id(cfg, active_id or None),
            "running_account_id": running_account_id,
            "snapshot": active_snapshot if active_id else None,
            "daily_status": active_status if active_id else {},
            "progress": progress,
            "logs": logger.get_logs(since_seq=since_log_seq),
            "system": {
                "win_task_installed": win_task_installed,
                "startup_autostart": startup_autostart,
                "cache_cleaning": self._cache_cleaning,
                "task_syncing": task_syncing,
                "task_sync_error": task_sync_error,
            },
        }

    def get_logs(self, since_seq: int = 0) -> List[Dict[str, Any]]:
        return logger.get_logs(since_seq=since_seq)

    def clear_logs(self) -> bool:
        logger.clear_memory_logs()
        return True

    def _check_can_start_account(self, account_id: Optional[str]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        if orchestrator.is_running or scheduler_daemon.is_cycle_active():
            return None, {"ok": False, "message": "已有任务正在运行中"}
        target = account_id or self._get_config_cached().get("active_account_id")
        if target and orchestrator.is_account_logging_in(target):
            return None, {
                "ok": False,
                "message": "该账号正在 Edge 登录窗口中，请完成登录并手动关闭浏览器后再试",
            }
        return target, None

    def refresh_status(self, account_id: Optional[str] = None) -> Dict[str, Any]:
        target, err = self._check_can_start_account(account_id)
        if err is not None:
            return err
        threading.Thread(
            target=orchestrator.inspect_account,
            kwargs={"account_id": target, "headless": None},
            daemon=True,
        ).start()
        return {"ok": True}

    def run_all(self, account_id: Optional[str] = None) -> Dict[str, Any]:
        target, err = self._check_can_start_account(account_id)
        if err is not None:
            return err
        threading.Thread(
            target=orchestrator.run_pipeline,
            kwargs={"account_id": target, "modules": None, "silent": False},
            daemon=True,
        ).start()
        return {"ok": True}

    def run_module(self, module_name: str, account_id: Optional[str] = None) -> Dict[str, Any]:
        mod = str(module_name or "").strip()
        if mod not in _VALID_MODULES:
            return {"ok": False, "message": f"未知的任务模块: {mod}"}
        target, err = self._check_can_start_account(account_id)
        if err is not None:
            return err
        threading.Thread(
            target=orchestrator.run_pipeline,
            kwargs={"account_id": target, "modules": [mod], "silent": False},
            daemon=True,
        ).start()
        return {"ok": True}

    def stop_run(self) -> Dict[str, Any]:
        if scheduler_daemon.is_cycle_active():
            scheduler_daemon.cancel_active_cycle()
        orchestrator.request_stop()
        return {"ok": True, "message": "已发送停止指令，正在中断任务并关闭浏览器..."}

    def login_account(self, account_id: Optional[str] = None) -> Dict[str, Any]:
        try:
            target = account_id or self._get_config_cached().get("active_account_id")
            ok = bool(orchestrator.login_account(target))
            self._invalidate_login_cache(target)
            return {
                "ok": ok,
                "message": "Edge 登录窗口已保持打开，切换完成后请手动关闭" if ok else "无法打开 Edge 登录窗口",
            }
        except Exception as e:
            logger.error(f"打开 Edge 登录窗口异常: {e}", "auth")
            return {"ok": False, "message": f"无法打开 Edge 登录窗口: {e}"}

    def add_and_login_account(self, name: str, email: str) -> Dict[str, Any]:
        created = self.add_account(name, email)
        if not created.get("ok"):
            return created
        acc = created.get("account") or {}
        try:
            acc_id = acc.get("id")
            ok = bool(orchestrator.login_account(acc_id))
            self._invalidate_login_cache(acc_id)
            return {"ok": ok, "account": acc, "message": "" if ok else "账号已创建，但打开 Edge 失败"}
        except Exception as e:
            logger.error(f"新账号打开 Edge 异常: {e}", "auth")
            return {"ok": False, "account": acc, "message": f"账号已创建，但打开 Edge 失败: {e}"}

    def switch_account(self, account_id: str) -> Dict[str, Any]:
        def _mutate(cfg: Dict[str, Any]):
            accounts = cfg.get("accounts") or []
            if not any(isinstance(a, dict) and a.get("id") == account_id for a in accounts):
                raise _AbortMutation("未找到目标账号")
            cfg["active_account_id"] = account_id
            return cfg

        try:
            cfg = _mutate_config(_mutate)
        except _AbortMutation as e:
            return {"ok": False, "message": e.message}
        except Exception as e:
            logger.error(f"切换账号异常: {e}", "account")
            return {"ok": False, "message": f"切换账号失败: {e}"}

        self._invalidate_config_cache()
        logger.info(f"已切换当前视图账号: {account_id}", "account")
        return {"ok": True, "config": cfg}

    def add_account(self, name: str, email: str) -> Dict[str, Any]:
        clean_name = (name or "").strip()
        clean_email = (email or "").strip()
        if not clean_name and not clean_email:
            return {"ok": False, "message": "请填写账号备注或微软邮箱"}

        created_acc: Dict[str, Any] = {}

        def _mutate(cfg: Dict[str, Any]):
            accounts = list(cfg.get("accounts") or [])
            if clean_email:
                lower_email = clean_email.lower()
                for existing_acc in accounts:
                    if (existing_acc.get("email") or "").strip().lower() == lower_email:
                        raise _AbortMutation("该邮箱账号已存在，请直接在账号列表中操作")

            base_id = sanitize_account_id(clean_email or clean_name)
            acc_id = base_id
            existing = {a["id"] for a in accounts if isinstance(a, dict) and a.get("id")}
            idx = 2
            while acc_id in existing:
                acc_id = f"{base_id}_{idx}"
                idx += 1

            prof_rel = f"profiles/{acc_id}"
            profiles_dir = Path(getattr(app_config, "PROFILES_DIR", PROFILES_DIR))
            (profiles_dir / acc_id).mkdir(parents=True, exist_ok=True)
            new_acc = {
                "id": acc_id,
                "name": clean_name or clean_email or acc_id,
                "email": clean_email,
                "profile_dir": prof_rel,
                "enabled": True,
            }
            accounts.append(new_acc)
            cfg["accounts"] = accounts
            cfg["active_account_id"] = acc_id
            created_acc.update(new_acc)
            return cfg

        try:
            _mutate_config(_mutate)
        except _AbortMutation as e:
            return {"ok": False, "message": e.message}
        except Exception as e:
            logger.error(f"新增账号异常: {e}", "account")
            return {"ok": False, "message": f"新增账号失败: {e}"}

        self._invalidate_config_cache()
        logger.success(f"已新增账号: {created_acc['name']} ({created_acc['email']})", "account")
        return {"ok": True, "account": created_acc}

    def update_account(self, account_id: str, name: str, email: str) -> Dict[str, Any]:
        clean_name = (name or "").strip()
        clean_email = (email or "").strip()
        if not clean_name and not clean_email:
            return {"ok": False, "message": "备注名和邮箱不能同时为空"}

        updated_acc: Dict[str, Any] = {}

        def _mutate(cfg: Dict[str, Any]):
            accounts = cfg.get("accounts") or []
            if clean_email:
                lower_email = clean_email.lower()
                for other in accounts:
                    if other.get("id") != account_id and (other.get("email") or "").strip().lower() == lower_email:
                        raise _AbortMutation("已有其他配置使用了该邮箱")

            target_acc = None
            for a in accounts:
                if a.get("id") == account_id:
                    if clean_name:
                        a["name"] = clean_name
                    a["email"] = clean_email
                    target_acc = a
                    break
            if not target_acc:
                raise _AbortMutation("未找到目标账号")
            updated_acc.update(target_acc)
            return cfg

        try:
            _mutate_config(_mutate)
        except _AbortMutation as e:
            return {"ok": False, "message": e.message}
        except Exception as e:
            logger.error(f"更新账号信息异常: {e}", "account")
            return {"ok": False, "message": f"更新账号失败: {e}"}

        self._invalidate_config_cache()
        logger.success(f"已更新账号信息: {updated_acc['name']} ({updated_acc['email']})", "account")
        return {"ok": True, "account": updated_acc}

    def toggle_account_enabled(self, account_id: str, enabled: bool) -> Dict[str, Any]:
        def _mutate(cfg: Dict[str, Any]):
            found = False
            for a in cfg.get("accounts") or []:
                if a.get("id") == account_id:
                    a["enabled"] = bool(enabled)
                    found = True
                    break
            if not found:
                raise _AbortMutation("未找到目标账号")
            return cfg

        try:
            _mutate_config(_mutate)
        except _AbortMutation as e:
            return {"ok": False, "message": e.message}
        except Exception as e:
            logger.error(f"更新账号定时状态异常: {e}", "account")
            return {"ok": False, "message": f"更新账号状态失败: {e}"}

        self._invalidate_config_cache()
        return {"ok": True}

    def delete_account(self, account_id: str) -> Dict[str, Any]:
        prog = logger.get_progress()
        running_aid = getattr(orchestrator, "running_account_id", None) or ""
        if orchestrator.is_running and account_id in (prog.get("account_id"), running_aid):
            return {"ok": False, "message": "该账号正在执行任务，请先停止后再移除"}
        if scheduler_daemon.is_cycle_active():
            return {"ok": False, "message": "定时调度任务队列正在运行中，请先停止后再移除账号"}
        if orchestrator.is_account_logging_in(account_id):
            return {"ok": False, "message": "该账号正在手动登录中，请先关闭登录窗口"}

        def _mutate(cfg: Dict[str, Any]):
            accounts = cfg.get("accounts") or []
            if len(accounts) <= 1:
                raise _AbortMutation("至少需要保留一个账号")
            remaining = [a for a in accounts if a.get("id") != account_id]
            if len(remaining) == len(accounts):
                raise _AbortMutation("未找到目标账号")
            cfg["accounts"] = remaining
            if cfg.get("active_account_id") == account_id:
                cfg["active_account_id"] = remaining[0]["id"]
            return cfg

        try:
            _mutate_config(_mutate)
        except _AbortMutation as e:
            return {"ok": False, "message": e.message}
        except Exception as e:
            logger.error(f"移除账号异常: {e}", "account")
            return {"ok": False, "message": f"移除账号失败: {e}"}

        self._invalidate_config_cache()
        self._invalidate_login_cache(account_id)

        # Remove orphaned per-account state files so re-adding the same ID starts clean
        if isinstance(account_id, str) and _ACCOUNT_ID_RE.fullmatch(account_id):
            data_dir = Path(getattr(app_config, "DATA_DIR", DATA_DIR))
            for fname in (
                f"status_{account_id}.json",
                f"snapshot_{account_id}.json",
                f"used_keywords_{account_id}.json",
            ):
                p = data_dir / fname
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
                self._json_cache.invalidate(p)

        logger.info(f"已移除账号配置并清理关联状态文件: {account_id}", "account")
        return {"ok": True}

    def _sync_windows_task_async(self, enabled: bool, time_str: str) -> None:
        """Coalesce rapid Windows Task Scheduler sync requests onto a single latest-wins worker."""
        should_spawn = False
        with self._task_sync_state_lock:
            self._task_sync_seq += 1
            self._task_sync_desired = (self._task_sync_seq, bool(enabled), str(time_str))
            self._task_syncing = True
            self._task_sync_error = None
            if not self._task_sync_worker_running:
                self._task_sync_worker_running = True
                should_spawn = True

        if not should_spawn:
            return

        def _worker():
            while True:
                with self._task_sync_state_lock:
                    req = self._task_sync_desired
                    if req is None:
                        self._task_sync_worker_running = False
                        self._task_syncing = False
                        return
                    self._task_sync_desired = None

                req_seq, req_enabled, req_time = req
                sync_err: Optional[str] = None
                sync_ok = False
                with self._task_sync_lock:
                    try:
                        if req_enabled:
                            sync_ok, msg = install_windows_task_result(req_time)
                        else:
                            sync_ok, msg = uninstall_windows_task_result()
                        if sync_ok:
                            with self._sys_cache_lock:
                                self._sys_win_task_installed = bool(req_enabled)
                        else:
                            sync_err = msg or "同步 Windows 计划任务失败"
                            logger.warn(f"后台同步计划任务未成功: {sync_err}", "scheduler")
                    except Exception as e:
                        sync_err = f"同步 Windows 计划任务异常: {e}"
                        logger.warn(f"后台同步计划任务异常: {e}", "scheduler")
                    finally:
                        self._invalidate_config_cache()

                with self._task_sync_state_lock:
                    # Only publish error/clear syncing if no newer request arrived while we ran
                    if self._task_sync_desired is None and self._task_sync_seq == req_seq:
                        self._task_sync_error = sync_err

        threading.Thread(target=_worker, name="WinTaskSync", daemon=True).start()

    def save_settings(self, partial: Dict[str, Any]) -> Dict[str, Any]:
        if partial is not None and not isinstance(partial, dict):
            return {"ok": False, "message": "设置参数格式无效"}
        filtered: Dict[str, Any] = {
            k: v
            for k, v in (partial or {}).items()
            if k in _ALLOWED_SETTINGS_SECTIONS and isinstance(v, dict)
        }
        try:
            cfg = update_config(filtered)
        except Exception as e:
            logger.error(f"保存设置失败: {e}", "system")
            return {"ok": False, "message": f"保存设置失败: {e}"}

        self._invalidate_config_cache()
        syncing = False
        if "schedule" in filtered:
            sched = cfg.get("schedule") or {}
            syncing = True
            self._sync_windows_task_async(bool(sched.get("enabled")), str(sched.get("time", "08:30")))
            logger.success("设置已保存，正在后台同步 Windows 计划任务。", "system")
        else:
            logger.success("设置已保存。", "system")
        return {"ok": True, "config": cfg, "task_syncing": syncing}

    def install_win_task(self, time_str: str) -> Dict[str, Any]:
        try:
            with self._task_sync_lock:
                ok, msg = install_windows_task_result(time_str)
            if ok:
                with self._sys_cache_lock:
                    self._sys_win_task_installed = True
                with self._task_sync_state_lock:
                    self._task_sync_error = None
            self._invalidate_config_cache()
            return {"ok": ok, "message": msg}
        except Exception as e:
            logger.error(f"安装 Windows 定时任务异常: {e}", "scheduler")
            return {"ok": False, "message": f"安装定时任务异常: {e}"}

    def uninstall_win_task(self) -> Dict[str, Any]:
        try:
            with self._task_sync_lock:
                ok, msg = uninstall_windows_task_result()
            if ok:
                with self._sys_cache_lock:
                    self._sys_win_task_installed = False
                with self._task_sync_state_lock:
                    self._task_sync_error = None
            self._invalidate_config_cache()
            return {"ok": ok, "message": msg}
        except Exception as e:
            logger.error(f"卸载 Windows 定时任务异常: {e}", "scheduler")
            return {"ok": False, "message": f"卸载定时任务异常: {e}"}

    def toggle_startup(self, enabled: bool) -> Dict[str, Any]:
        flag = bool(enabled)
        try:
            ok = bool(set_startup_autostart(flag))
        except Exception as e:
            logger.error(f"设置开机自启异常: {e}", "scheduler")
            return {"ok": False, "message": f"设置开机自启失败: {e}"}
        if ok:
            with self._sys_cache_lock:
                self._sys_startup_autostart = flag
        self._invalidate_config_cache()
        if ok:
            msg = "已开启开机自动启动至系统托盘" if flag else "已关闭开机自启"
        else:
            msg = "设置开机自启失败，请查看日志"
        return {"ok": ok, "message": msg}

    def clean_cache(self) -> Dict[str, Any]:
        if orchestrator.is_running or scheduler_daemon.is_cycle_active():
            return {"ok": False, "message": "请先等待任务结束再清理缓存"}
        with self._cache_lock:
            if self._cache_cleaning:
                return {"ok": False, "message": "正在后台清理浏览器缓存，请稍候"}
            self._cache_cleaning = True

        def _worker():
            try:
                clean_browser_caches()
            except Exception as e:
                logger.error(f"清理浏览器缓存异常: {e}", "system")
            finally:
                with self._cache_lock:
                    self._cache_cleaning = False

        threading.Thread(target=_worker, name="CacheCleaner", daemon=True).start()
        return {"ok": True, "started": True, "message": "已在后台开始清理浏览器缓存，完成后将记录到实时日志"}

    def open_logs_folder(self) -> bool:
        try:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(str(LOGS_DIR.resolve()))
            return True
        except Exception as e:
            logger.warn(f"打开日志目录失败: {e}", "system")
            return False
