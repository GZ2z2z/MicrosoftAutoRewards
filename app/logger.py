# -*- coding: utf-8 -*-
"""
Thread-safe structured logger with ring buffer and live UI event listeners.
"""

from __future__ import annotations

import sys
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

from app.config import LOGS_DIR


class AppLogger:
    def __init__(self, max_entries: int = 500):
        self._lock = threading.RLock()
        self._entries: Deque[Dict[str, Any]] = deque(maxlen=max_entries)
        self._seq = 0
        self._log_file = LOGS_DIR / "rewards.log"
        self._progress: Dict[str, Any] = {
            "running": False,
            "stage": "idle",
            "percent": 0,
            "detail": "就绪",
            "account_id": "",
        }
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []

    def log(self, message: str, level: str = "INFO", stage: str = "system"):
        ts = datetime.now().strftime("%H:%M:%S")
        full_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts": ts,
                "full_ts": full_ts,
                "level": level.upper(),
                "stage": stage,
                "message": str(message),
            }
            self._entries.append(entry)
            try:
                LOGS_DIR.mkdir(parents=True, exist_ok=True)
                with open(self._log_file, "a", encoding="utf-8", errors="replace") as f:
                    f.write(f"[{full_ts}] [{entry['level']}] [{stage}] {message}\n")
            except Exception:
                pass
            if not getattr(sys, "frozen", False):
                try:
                    print(f"[{ts}] [{entry['level']}] {message}", flush=True)
                except Exception:
                    pass
            listeners = list(self._listeners)

        for cb in listeners:
            try:
                cb(entry)
            except Exception:
                pass

    def info(self, message: str, stage: str = "system"):
        self.log(message, "INFO", stage)

    def success(self, message: str, stage: str = "system"):
        self.log(message, "SUCCESS", stage)

    def warn(self, message: str, stage: str = "system"):
        self.log(message, "WARN", stage)

    def error(self, message: str, stage: str = "system"):
        self.log(message, "ERROR", stage)

    def set_progress(self, running: bool, stage: str, percent: int, detail: str, account_id: Optional[str] = None):
        with self._lock:
            self._progress["running"] = running
            self._progress["stage"] = stage
            self._progress["percent"] = max(0, min(100, int(percent)))
            self._progress["detail"] = detail
            if account_id is not None:
                self._progress["account_id"] = account_id

    def get_progress(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._progress)

    def get_logs(self, since_seq: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            if since_seq <= 0:
                return list(self._entries)
            return [e for e in self._entries if e["seq"] > since_seq]

    def clear_memory_logs(self):
        with self._lock:
            self._entries.clear()

    def subscribe(self, cb: Callable[[Dict[str, Any]], None]):
        with self._lock:
            if cb not in self._listeners:
                self._listeners.append(cb)


logger = AppLogger()
