# -*- coding: utf-8 -*-
"""
Core application configuration and frozen-aware path management.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, List, Optional


def get_bundle_dir() -> Path:
    """Directory containing bundled read-only assets (app/ui/web, icon, etc.)."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS).resolve()
    return Path(__file__).resolve().parent.parent


def get_app_dir() -> Path:
    """Directory containing mutable runtime data (data/, profiles/, logs/)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


BUNDLE_DIR = get_bundle_dir()
APP_DIR = get_app_dir()
DATA_DIR = APP_DIR / "data"
PROFILES_DIR = APP_DIR / "profiles"
LOGS_DIR = APP_DIR / "logs"
CONFIG_FILE = DATA_DIR / "app_config.json"

_CONFIG_LOCK = threading.RLock()

DEFAULT_CONFIG: Dict[str, Any] = {
    "accounts": [],
    "active_account_id": "",
    "schedule": {
        "enabled": True,
        "time": "08:30",
        "retry_interval_min": 60,
        "run_on_startup": True,
        "win_task_installed": False,
    },
    "tasks": {
        "daily_set": True,
        "earn_tasks": True,
        "mobile_checkin": True,
        "edge_browse": True,
        "bing_search": True,
        "auto_claim": True,
    },
    "browser": {
        "engine": "edge",
        "headless_for_tasks": True,
        "edge_browse_mode": "headless",
        "min_search_delay": 8.0,
        "max_search_delay": 13.0,
        "edge_browse_max_extra_min": 15,
    },
    "ui": {
        "theme": "light",
        "minimize_to_tray": True,
    },
}


def sanitize_account_id(email_or_name: str) -> str:
    raw = (email_or_name or "account").strip().lower()
    cleaned = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    return cleaned or "account"


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    result = deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = deepcopy(v)
    return result


def _discover_legacy_email(profile_dir: Path) -> str:
    pref = profile_dir / "Default" / "Preferences"
    if pref.exists():
        try:
            data = json.loads(pref.read_text(encoding="utf-8", errors="ignore"))
            acct_info = data.get("account_info") or []
            if isinstance(acct_info, list) and acct_info:
                email = acct_info[0].get("email") or ""
                if email:
                    return email
        except Exception:
            pass
    local_state = profile_dir / "Local State"
    if local_state.exists():
        try:
            data = json.loads(local_state.read_text(encoding="utf-8", errors="ignore"))
            cache = (data.get("profile") or {}).get("info_cache") or {}
            for info in cache.values():
                un = info.get("user_name") or ""
                if un:
                    return un
        except Exception:
            pass
    return ""


def _ensure_dirs():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)


def _bootstrap_accounts(cfg: Dict[str, Any]) -> Dict[str, Any]:
    accounts: List[Dict[str, Any]] = cfg.get("accounts") or []
    existing_ids = {a.get("id") for a in accounts}
    existing_dirs = {str(Path(a.get("profile_dir", "")).resolve()) for a in accounts if a.get("profile_dir")}

    legacy_edge = APP_DIR / "edge_profile"
    if legacy_edge.exists() and any(legacy_edge.iterdir()):
        resolved = str(legacy_edge.resolve())
        if resolved not in existing_dirs:
            legacy_email = _discover_legacy_email(legacy_edge)
            acc_id = "legacy_main"
            while acc_id in existing_ids:
                acc_id += "_1"
            accounts.append(
                {
                    "id": acc_id,
                    "name": "主账号" if legacy_email else "默认 Edge 账号",
                    "email": legacy_email or "未识别邮箱",
                    "profile_dir": "edge_profile",
                    "enabled": True,
                }
            )
            existing_ids.add(acc_id)
            existing_dirs.add(resolved)

    if not accounts:
        default_profile = PROFILES_DIR / "default"
        default_profile.mkdir(parents=True, exist_ok=True)
        accounts.append(
            {
                "id": "default",
                "name": "默认账号",
                "email": "",
                "profile_dir": "profiles/default",
                "enabled": True,
            }
        )

    cfg["accounts"] = accounts
    if not cfg.get("active_account_id") or cfg["active_account_id"] not in {a["id"] for a in accounts}:
        cfg["active_account_id"] = accounts[0]["id"] if accounts else ""
    return cfg


def load_config() -> Dict[str, Any]:
    with _CONFIG_LOCK:
        _ensure_dirs()
        loaded: Dict[str, Any] = {}
        if CONFIG_FILE.exists():
            try:
                loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            except Exception:
                loaded = {}
        cfg = _deep_merge(DEFAULT_CONFIG, loaded)
        had_file = CONFIG_FILE.exists()
        before_str = json.dumps(cfg, sort_keys=True, ensure_ascii=False)
        cfg = _bootstrap_accounts(cfg)
        after_str = json.dumps(cfg, sort_keys=True, ensure_ascii=False)
        if not had_file or before_str != after_str:
            save_config(cfg)
        return cfg


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    with _CONFIG_LOCK:
        _ensure_dirs()
        merged = _deep_merge(DEFAULT_CONFIG, cfg)
        CONFIG_FILE.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        return merged


def update_config(partial: Dict[str, Any]) -> Dict[str, Any]:
    with _CONFIG_LOCK:
        current = load_config()
        updated = _deep_merge(current, partial)
        return save_config(updated)


def get_account_by_id(cfg: Dict[str, Any], account_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    target = account_id or cfg.get("active_account_id")
    for acc in cfg.get("accounts") or []:
        if acc.get("id") == target:
            return acc
    accounts = cfg.get("accounts") or []
    return accounts[0] if accounts else None


def resolve_profile_dir(account: Dict[str, Any]) -> Path:
    raw = account.get("profile_dir") or f"profiles/{account.get('id', 'default')}"
    p = Path(raw)
    if not p.is_absolute():
        p = APP_DIR / p
    p.mkdir(parents=True, exist_ok=True)
    return p.resolve()


def get_status_file(account_id: str) -> Path:
    _ensure_dirs()
    return DATA_DIR / f"status_{account_id}.json"


def get_snapshot_file(account_id: str) -> Path:
    _ensure_dirs()
    return DATA_DIR / f"snapshot_{account_id}.json"


def get_mobile_oauth_file(account_id: str, profile_dir: Optional[Path] = None) -> Path:
    if profile_dir is not None:
        profile_dir.mkdir(parents=True, exist_ok=True)
        return profile_dir / "mobile_oauth.json"
    _ensure_dirs()
    return PROFILES_DIR / account_id / "mobile_oauth.json"
