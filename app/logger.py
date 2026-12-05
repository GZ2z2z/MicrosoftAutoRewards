# -*- coding: utf-8 -*-
"""
Thread-safe structured logger with ring buffer, rotating file output, and live UI event listeners.
"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import sys
import threading
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

from app.config import LOGS_DIR


class _SafeRotatingFileHandler(RotatingFileHandler):
    """
    Windows-safe RotatingFileHandler: if another process holds the log file open
    during rotation (WinError 32 / PermissionError), skip rollover gracefully and
    reopen the active file for append so file logging never permanently halts.
    """

    def doRollover(self):
        try:
            super().doRollover()
        except PermissionError:
            if not self.delay and self.stream is None:
                try:
                    self.stream = self._open()
                except Exception:
                    self.stream = None


class AppLogger:
    def __init__(
        self,
        max_entries: int = 500,
        max_bytes: int = 5 * 1024 * 1024,
        backup_count: int = 3,
    ):
        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._entries: Deque[Dict[str, Any]] = deque(maxlen=max_entries)
        self._seq = 0
        self._log_file = LOGS_DIR / "rewards.log"
        self._max_bytes = max_bytes
        self._backup_count = backup_count
        self._file_handler: Optional[RotatingFileHandler] = None
        self._file_handler_path: Optional[Path] = None
        self._progress: Dict[str, Any] = {
            "running": False,
            "stage": "idle",
            "percent": 0,
            "detail": "就绪",
            "account_id": "",
        }
        self._listeners: List[Callable[[Dict[str, Any]], None]] = []

    def _get_file_handler(self) -> RotatingFileHandler:
        target_path = Path(self._log_file)
        if self._file_handler is None or self._file_handler_path != target_path:
            if self._file_handler is not None:
                try:
                    self._file_handler.close()
                except Exception:
                    pass
            target_path.parent.mkdir(parents=True, exist_ok=True)
            handler = _SafeRotatingFileHandler(
                str(target_path),
                maxBytes=self._max_bytes,
                backupCount=self._backup_count,
                encoding="utf-8",
                delay=True,
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._file_handler = handler
            self._file_handler_path = target_path
        return self._file_handler

    def set_log_file(self, path: Path) -> None:
        with self._io_lock:
            self._log_file = Path(path)
            if self._file_handler is not None and self._file_handler_path != self._log_file:
                try:
                    self._file_handler.flush()
                    self._file_handler.close()
                except Exception:
                    pass
                self._file_handler = None
                self._file_handler_path = None

    def _write_file_line(self, line: str):
        with self._io_lock:
            try:
                handler = self._get_file_handler()
                record = logging.LogRecord(
                    name="MicrosoftRewards",
                    level=logging.INFO,
                    pathname="",
                    lineno=0,
                    msg=line,
                    args=(),
                    exc_info=None,
                )
                handler.emit(record)
            except Exception:
                pass

    def close(self):
        with self._io_lock:
            if self._file_handler is not None:
                try:
                    self._file_handler.flush()
                    self._file_handler.close()
                except Exception:
                    pass
                self._file_handler = None
                self._file_handler_path = None

    def log(self, message: str, level: str = "INFO", stage: str = "system"):
        now = datetime.now()
        ts = now.strftime("%H:%M:%S")
        full_ts = now.strftime("%Y-%m-%d %H:%M:%S")
        lvl = level.upper()
        msg_str = str(message)

        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts": ts,
                "full_ts": full_ts,
                "level": lvl,
                "stage": stage,
                "message": msg_str,
            }
            self._entries.append(entry)
            listeners = list(self._listeners)

        # File I/O and console output stay completely outside self._lock
        self._write_file_line(f"[{full_ts}] [{lvl}] [{stage}] {msg_str}")
        if not getattr(sys, "frozen", False):
            try:
                print(f"[{ts}] [{lvl}] {msg_str}", flush=True)
            except Exception:
                pass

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
