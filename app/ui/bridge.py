# -*- coding: utf-8 -*-
"""
Python <-> JavaScript API bridge exposed to pywebview UI.
All long-running browser operations dispatch onto background worker threads.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional

from app.config import (
    LOGS_DIR,
    PROFILES_DIR,
    get_account_by_id,
    get_mobile_oauth_file,
    load_config,
    resolve_profile_dir,
    sanitize_account_id,
    save_config,
    update_config,
)
from app.engine.orchestrator import load_account_status, load_cached_snapshot, orchestrator
from app.logger import logger
from app.scheduler.win_task import (
    clean_browser_caches,
    install_windows_task,
    is_startup_autostart,
    is_windows_task_installed,
    set_startup_autostart,
    uninstall_windows_task,
)


class DesktopBridge:
    def __init__(self):
        self._window = None

    def set_window(self, window):
        self._window = window

    def get_state(self, since_log_seq: int = 0) -> Dict[str, Any]:
        cfg = load_config()
        active_id = cfg.get("active_account_id", "")
        accounts_view: List[Dict[str, Any]] = []
        active_snapshot: Optional[Dict[str, Any]] = None
        for acc in cfg.get("accounts") or []:
            aid = acc["id"]
            prof_dir = resolve_profile_dir(acc)
            oauth_exists = get_mobile_oauth_file(aid, prof_dir).exists()
            st = load_account_status(aid)
            cached_snap = load_cached_snapshot(aid)
            if aid == active_id:
                active_snapshot = cached_snap
            accounts_view.append(
                {
                    **acc,
                    "oauth_ready": oauth_exists,
                    "daily_status": st,
                    "logging_in": orchestrator.is_account_logging_in(aid),
                    "detected_name": (cached_snap.get("account_name", "") if cached_snap else ""),
                }
            )

        snapshot = active_snapshot if active_id else None
        status = load_account_status(active_id) if active_id else {}

        return {
            "config": cfg,
            "accounts": accounts_view,
            "active_account": get_account_by_id(cfg, active_id),
            "snapshot": snapshot,
            "daily_status": status,
            "progress": logger.get_progress(),
            "logs": logger.get_logs(since_seq=since_log_seq),
            "system": {
                "win_task_installed": is_windows_task_installed(),
                "startup_autostart": is_startup_autostart(),
            },
        }

    def get_logs(self, since_seq: int = 0) -> List[Dict[str, Any]]:
        return logger.get_logs(since_seq=since_seq)

    def clear_logs(self) -> bool:
        logger.clear_memory_logs()
        return True

    def refresh_status(self, account_id: Optional[str] = None) -> Dict[str, Any]:
        if orchestrator.is_running:
            return {"ok": False, "message": "已有任务正在运行中"}
        target = account_id or load_config().get("active_account_id")
        threading.Thread(
            target=orchestrator.inspect_account,
            kwargs={"account_id": target, "headless": None},
            daemon=True,
        ).start()
        return {"ok": True}

    def run_all(self, account_id: Optional[str] = None) -> Dict[str, Any]:
        if orchestrator.is_running:
            return {"ok": False, "message": "已有任务正在运行中"}
        target = account_id or load_config().get("active_account_id")
        threading.Thread(
            target=orchestrator.run_pipeline,
            kwargs={"account_id": target, "modules": None, "silent": False},
            daemon=True,
        ).start()
        return {"ok": True}

    def run_module(self, module_name: str, account_id: Optional[str] = None) -> Dict[str, Any]:
        if orchestrator.is_running:
            return {"ok": False, "message": "已有任务正在运行中"}
        target = account_id or load_config().get("active_account_id")
        threading.Thread(
            target=orchestrator.run_pipeline,
            kwargs={"account_id": target, "modules": [module_name], "silent": False},
            daemon=True,
        ).start()
        return {"ok": True}

    def stop_run(self) -> Dict[str, Any]:
        orchestrator.request_stop()
        return {"ok": True}

    def login_account(self, account_id: Optional[str] = None) -> Dict[str, Any]:
        target = account_id or load_config().get("active_account_id")
        ok = orchestrator.login_account(target)
        return {
            "ok": ok,
            "message": "Edge 登录窗口已保持打开，切换完成后请手动关闭" if ok else "无法打开 Edge 登录窗口",
        }

    def add_and_login_account(self, name: str, email: str) -> Dict[str, Any]:
        created = self.add_account(name, email)
        if not created.get("ok"):
            return created
        acc = created.get("account") or {}
        ok = orchestrator.login_account(acc.get("id"))
        return {"ok": ok, "account": acc, "message": "" if ok else "账号已创建，但打开 Edge 失败"}

    def switch_account(self, account_id: str) -> Dict[str, Any]:
        cfg = update_config({"active_account_id": account_id})
        logger.info(f"已切换当前视图账号: {account_id}", "account")
        return {"ok": True, "config": cfg}

    def add_account(self, name: str, email: str) -> Dict[str, Any]:
        clean_name = (name or "").strip()
        clean_email = (email or "").strip()
        if not clean_name and not clean_email:
            return {"ok": False, "message": "请填写账号备注或微软邮箱"}

        cfg = load_config()
        accounts = cfg.get("accounts") or []
        if clean_email:
            lower_email = clean_email.lower()
            for existing_acc in accounts:
                if (existing_acc.get("email") or "").strip().lower() == lower_email:
                    return {"ok": False, "message": "该邮箱账号已存在，请直接在账号列表中操作"}

        base_id = sanitize_account_id(clean_email or clean_name)
        acc_id = base_id
        existing = {a["id"] for a in accounts}
        idx = 2
        while acc_id in existing:
            acc_id = f"{base_id}_{idx}"
            idx += 1

        prof_rel = f"profiles/{acc_id}"
        (PROFILES_DIR / acc_id).mkdir(parents=True, exist_ok=True)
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
        save_config(cfg)
        logger.success(f"已新增账号: {new_acc['name']} ({new_acc['email']})", "account")
        return {"ok": True, "account": new_acc}

    def update_account(self, account_id: str, name: str, email: str) -> Dict[str, Any]:
        clean_name = (name or "").strip()
        clean_email = (email or "").strip()
        if not clean_name and not clean_email:
            return {"ok": False, "message": "备注名和邮箱不能同时为空"}

        cfg = load_config()
        accounts = cfg.get("accounts") or []
        if clean_email:
            lower_email = clean_email.lower()
            for other in accounts:
                if other["id"] != account_id and (other.get("email") or "").strip().lower() == lower_email:
                    return {"ok": False, "message": "已有其他配置使用了该邮箱"}

        target_acc = None
        for a in accounts:
            if a["id"] == account_id:
                if clean_name:
                    a["name"] = clean_name
                a["email"] = clean_email
                target_acc = a
                break
        if not target_acc:
            return {"ok": False, "message": "未找到目标账号"}

        save_config(cfg)
        logger.success(f"已更新账号信息: {target_acc['name']} ({target_acc['email']})", "account")
        return {"ok": True, "account": target_acc}

    def toggle_account_enabled(self, account_id: str, enabled: bool) -> Dict[str, Any]:
        cfg = load_config()
        for a in cfg.get("accounts") or []:
            if a["id"] == account_id:
                a["enabled"] = bool(enabled)
        save_config(cfg)
        return {"ok": True}

    def delete_account(self, account_id: str) -> Dict[str, Any]:
        cfg = load_config()
        accounts = cfg.get("accounts") or []
        if len(accounts) <= 1:
            return {"ok": False, "message": "至少需要保留一个账号"}
        cfg["accounts"] = [a for a in accounts if a["id"] != account_id]
        if cfg.get("active_account_id") == account_id:
            cfg["active_account_id"] = cfg["accounts"][0]["id"]
        save_config(cfg)
        logger.info(f"已移除账号配置: {account_id}", "account")
        return {"ok": True}

    def save_settings(self, partial: Dict[str, Any]) -> Dict[str, Any]:
        cfg = update_config(partial)
        if "schedule" in (partial or {}):
            sched = cfg.get("schedule") or {}
            if sched.get("enabled"):
                install_windows_task(sched.get("time", "08:30"))
            else:
                uninstall_windows_task()
            cfg = load_config()
        logger.success("设置已保存并同步后台计划任务。", "system")
        return {"ok": True, "config": cfg}

    def install_win_task(self, time_str: str) -> Dict[str, Any]:
        ok = install_windows_task(time_str)
        return {"ok": ok}

    def uninstall_win_task(self) -> Dict[str, Any]:
        ok = uninstall_windows_task()
        return {"ok": ok}

    def toggle_startup(self, enabled: bool) -> Dict[str, Any]:
        ok = set_startup_autostart(bool(enabled))
        return {"ok": ok}

    def clean_cache(self) -> Dict[str, Any]:
        if orchestrator.is_running:
            return {"ok": False, "message": "请先等待任务结束再清理缓存"}
        res = clean_browser_caches()
        return {"ok": True, **res}

    def open_logs_folder(self) -> bool:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(str(LOGS_DIR.resolve()))
        return True
