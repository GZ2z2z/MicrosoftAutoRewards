# -*- coding: utf-8 -*-
"""
Core application configuration and frozen-aware path management.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Union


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


APP_VERSION = "2.2.2"

BUNDLE_DIR = get_bundle_dir()
APP_DIR = get_app_dir()
DATA_DIR = APP_DIR / "data"
PROFILES_DIR = APP_DIR / "profiles"
LOGS_DIR = APP_DIR / "logs"
CONFIG_FILE = DATA_DIR / "app_config.json"

_CONFIG_LOCK = threading.RLock()
_CONFIG_FILE_LOCK_LOCAL = threading.local()
_ACCOUNT_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]+")


@contextlib.contextmanager
def file_lock(lock_path: Union[str, Path], timeout: float = 5.0) -> Iterator[bool]:
    """
    Cross-process advisory file lock (msvcrt on Windows, fcntl on POSIX).
    Never unlinks the lockfile on release to avoid cross-process inode races.
    Yields True if the lock was acquired, False on timeout/error.
    """
    target = Path(lock_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = None
    acquired = False
    deadline = time.monotonic() + max(0.05, float(timeout))
    try:
        try:
            handle = open(target, "a+b")
        except OSError:
            yield False
            return

        while True:
            try:
                handle.seek(0)
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.025)

        yield acquired
    finally:
        if handle is not None:
            if acquired:
                try:
                    handle.seek(0)
                    if sys.platform == "win32":
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                handle.close()
            except OSError:
                pass


@contextlib.contextmanager
def _config_transaction_lock() -> Iterator[None]:
    """Re-entrant in-process RLock + cross-process file lock for app_config.json."""
    with _CONFIG_LOCK:
        depth = int(getattr(_CONFIG_FILE_LOCK_LOCAL, "depth", 0))
        _CONFIG_FILE_LOCK_LOCAL.depth = depth + 1
        try:
            if depth == 0:
                lock_path = Path(CONFIG_FILE).with_name(".app_config.lock")
                with file_lock(lock_path, timeout=5.0):
                    yield
            else:
                yield
        finally:
            _CONFIG_FILE_LOCK_LOCAL.depth = max(0, int(getattr(_CONFIG_FILE_LOCK_LOCAL, "depth", 1)) - 1)

DEFAULT_CONFIG: Dict[str, Any] = {
    "accounts": [],
    "active_account_id": "",
    "legacy_migrated": False,
    "schedule": {
        "enabled": True,
        "time": "08:30",
        "retry_interval_min": 60,
        "max_daily_attempts": 2,
        "run_on_startup": True,
        "auto_run_on_launch": False,
        "win_task_installed": False,
        "random_jitter_min": 30,
        "account_gap_min": 8,
        "account_gap_max": 20,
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
        "min_search_delay": 20.0,
        "max_search_delay": 45.0,
        "edge_browse_max_extra_min": 15,
        "mobile_read_delay_min": 18.0,
        "mobile_read_delay_max": 42.0,
    },
    "ui": {
        "theme": "light",
        "minimize_to_tray": True,
    },
}


def validate_account_id(account_id: str) -> str:
    """Strictly validate account_id against path traversal or illegal characters."""
    if not isinstance(account_id, str) or not _ACCOUNT_ID_PATTERN.fullmatch(account_id):
        raise ValueError(f"Invalid account_id: {account_id!r}")
    return account_id


def sanitize_account_id(email_or_name: str) -> str:
    raw = (email_or_name or "account").strip().lower()
    cleaned = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")
    return cleaned or "account"


def atomic_write_json(path: Union[str, Path], data: Any) -> None:
    """Atomically serialize JSON to disk via temp file + flush + fsync + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            json.dump(data, tmp, ensure_ascii=False, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())

        last_err: Optional[Exception] = None
        for attempt in range(4):
            try:
                os.replace(tmp_path, str(target))
                tmp_path = None
                return
            except PermissionError as e:
                last_err = e
                time.sleep(0.025 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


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
    existing_dirs = set()
    for a in accounts:
        raw_dir = a.get("profile_dir")
        if raw_dir:
            p = Path(raw_dir)
            if not p.is_absolute():
                p = APP_DIR / p
            existing_dirs.add(str(p.resolve()))

    if not cfg.get("legacy_migrated"):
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
        cfg["legacy_migrated"] = True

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


def load_config(raise_on_error: bool = False) -> Dict[str, Any]:
    with _config_transaction_lock():
        _ensure_dirs()
        loaded: Dict[str, Any] = {}
        had_file = CONFIG_FILE.exists()
        parse_failed = False
        last_err: Optional[Exception] = None

        if had_file:
            for attempt in range(3):
                try:
                    raw_text = CONFIG_FILE.read_text(encoding="utf-8")
                    parsed = json.loads(raw_text)
                    if not isinstance(parsed, dict):
                        raise ValueError("Config root is not a JSON object")
                    loaded = parsed
                    parse_failed = False
                    last_err = None
                    break
                except Exception as exc:
                    parse_failed = True
                    last_err = exc
                    if attempt < 2:
                        time.sleep(0.05)

            if parse_failed:
                # Never overwrite a corrupt or transiently unreadable app_config.json on disk.
                try:
                    backup_path = CONFIG_FILE.with_name(f"{CONFIG_FILE.name}.corrupt.bak")
                    if not backup_path.exists():
                        shutil.copy2(CONFIG_FILE, backup_path)
                except Exception:
                    pass
                if raise_on_error:
                    raise RuntimeError(f"Failed to read/parse {CONFIG_FILE}: {last_err}") from last_err
                cfg = _deep_merge(DEFAULT_CONFIG, {})
                return _bootstrap_accounts(cfg)

        cfg = _deep_merge(DEFAULT_CONFIG, loaded)
        if isinstance(cfg.get("browser"), dict):
            cfg["browser"].pop("api_first_inspect", None)
        before_str = json.dumps(loaded, sort_keys=True, ensure_ascii=False)
        cfg = _bootstrap_accounts(cfg)
        after_str = json.dumps(cfg, sort_keys=True, ensure_ascii=False)
        if not had_file or before_str != after_str:
            save_config(cfg)
        return cfg


def save_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    with _config_transaction_lock():
        _ensure_dirs()
        merged = _deep_merge(DEFAULT_CONFIG, cfg)
        if isinstance(merged.get("browser"), dict):
            merged["browser"].pop("api_first_inspect", None)
        atomic_write_json(CONFIG_FILE, merged)
        return merged


def mutate_config(fn: Callable[[Dict[str, Any]], Any]) -> Dict[str, Any]:
    """Thread-safe and cross-process atomic read-modify-write helper."""
    with _config_transaction_lock():
        cfg = load_config(raise_on_error=True)
        res = fn(cfg)
        if isinstance(res, dict) and res is not cfg:
            cfg = res
        return save_config(cfg)


def update_config(partial: Dict[str, Any]) -> Dict[str, Any]:
    return mutate_config(lambda current: _deep_merge(current, partial))


def get_account_by_id(
    cfg: Dict[str, Any],
    account_id: Optional[str] = None,
    fallback_first: bool = False,
) -> Optional[Dict[str, Any]]:
    accounts = cfg.get("accounts") or []
    if account_id is None:
        target = cfg.get("active_account_id")
        for acc in accounts:
            if acc.get("id") == target:
                return acc
        return accounts[0] if accounts else None

    for acc in accounts:
        if acc.get("id") == account_id:
            return acc
    if fallback_first and accounts:
        return accounts[0]
    return None


def resolve_profile_dir(account: Dict[str, Any]) -> Path:
    acc_id = account.get("id")
    if acc_id is not None and acc_id != "":
        validate_account_id(str(acc_id))
    raw = account.get("profile_dir") or f"profiles/{acc_id or 'default'}"
    p = Path(raw)
    if not p.is_absolute():
        p = APP_DIR / p
    p.mkdir(parents=True, exist_ok=True)
    return p.resolve()


def _resolve_profile_dir_arg(acc_or_dir: Union[Dict[str, Any], Path, str]) -> Path:
    if isinstance(acc_or_dir, Path):
        acc_or_dir.mkdir(parents=True, exist_ok=True)
        return acc_or_dir.resolve()
    if isinstance(acc_or_dir, dict):
        return resolve_profile_dir(acc_or_dir)
    if isinstance(acc_or_dir, str):
        acc_id = validate_account_id(acc_or_dir)
        p = PROFILES_DIR / acc_id
        p.mkdir(parents=True, exist_ok=True)
        return p.resolve()
    raise TypeError(f"Unsupported account/profile argument: {type(acc_or_dir).__name__}")


def get_status_file(account_id: str) -> Path:
    acc_id = validate_account_id(account_id)
    _ensure_dirs()
    return DATA_DIR / f"status_{acc_id}.json"


def get_snapshot_file(account_id: str) -> Path:
    acc_id = validate_account_id(account_id)
    _ensure_dirs()
    return DATA_DIR / f"snapshot_{acc_id}.json"


def get_used_keywords_file(account_id: str) -> Path:
    acc_id = validate_account_id(account_id)
    _ensure_dirs()
    return DATA_DIR / f"used_keywords_{acc_id}.json"


def get_mobile_oauth_file(account_id: str, profile_dir: Optional[Path] = None) -> Path:
    acc_id = validate_account_id(account_id)
    if profile_dir is not None:
        profile_dir.mkdir(parents=True, exist_ok=True)
        return profile_dir / "mobile_oauth.json"
    _ensure_dirs()
    p = PROFILES_DIR / acc_id
    p.mkdir(parents=True, exist_ok=True)
    return p / "mobile_oauth.json"


def get_web_cookies_file(acc: Union[Dict[str, Any], Path, str]) -> Path:
    return _resolve_profile_dir_arg(acc) / "web_cookies.bin"


def get_mobile_device_file(acc: Union[Dict[str, Any], Path, str]) -> Path:
    return _resolve_profile_dir_arg(acc) / "mobile_device.json"


def get_login_sentinel_file(acc: Union[Dict[str, Any], Path, str]) -> Path:
    return _resolve_profile_dir_arg(acc) / ".login_session.json"
