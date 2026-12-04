# -*- coding: utf-8 -*-
"""Shared test helpers and fixtures for isolated offline testing."""

from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path
from typing import Iterator
from unittest import mock

import app.config as cfg_mod


@contextlib.contextmanager
def isolated_config_env() -> Iterator[Path]:
    """Redirect app.config paths to a fresh temporary directory."""
    with tempfile.TemporaryDirectory(prefix="ms_rewards_test_") as td:
        root = Path(td).resolve()
        data_dir = root / "data"
        profiles_dir = root / "profiles"
        logs_dir = root / "logs"
        config_file = data_dir / "app_config.json"
        data_dir.mkdir(parents=True, exist_ok=True)
        profiles_dir.mkdir(parents=True, exist_ok=True)
        logs_dir.mkdir(parents=True, exist_ok=True)

        with (
            mock.patch.object(cfg_mod, "APP_DIR", root),
            mock.patch.object(cfg_mod, "DATA_DIR", data_dir),
            mock.patch.object(cfg_mod, "PROFILES_DIR", profiles_dir),
            mock.patch.object(cfg_mod, "LOGS_DIR", logs_dir),
            mock.patch.object(cfg_mod, "CONFIG_FILE", config_file),
        ):
            yield root
