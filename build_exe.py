# -*- coding: utf-8 -*-
"""
Build script to package Microsoft Rewards Desktop into a standalone Windows .exe.
"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from app.ui.tray import ensure_icon_files


def main():
    icon_path = ensure_icon_files()
    dist_dir = ROOT / "dist"
    build_dir = ROOT / "build"
    spec_file = ROOT / "MicrosoftRewardsDesktop.spec"

    for p in (build_dir, spec_file):
        if p.exists():
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name",
        "MicrosoftRewardsDesktop",
        "--icon",
        str(icon_path),
        "--add-data",
        f"{ROOT / 'app' / 'ui' / 'web'};app/ui/web",
        "--add-data",
        f"{icon_path};app/ui/assets",
        "--collect-all",
        "selenium",
    ]

    if importlib.util.find_spec("curl_cffi") is not None:
        cmd.extend(["--collect-all", "curl_cffi"])
        cmd.extend(["--hidden-import", "curl_cffi", "--hidden-import", "curl_cffi.requests"])

    hidden_imports = [
        "selenium",
        "selenium.webdriver.edge.webdriver",
        "selenium.webdriver.edge.service",
        "selenium.webdriver.edge.options",
        "selenium.webdriver.chrome.webdriver",
        "selenium.webdriver.chrome.service",
        "selenium.webdriver.chrome.options",
        "requests",
        "certifi",
        "cffi",
        "psutil",
        "cryptography",
        "webview",
        "clr_loader",
        "pythonnet",
        "pystray",
        "pystray._win32",
        "PIL",
        "PIL.Image",
        "PIL.ImageDraw",
        "xml.etree.ElementTree",
        "app.engine.rewards_api",
        "app.engine.mobile_checkin",
        "app.engine.inspector",
        "app.engine.orchestrator",
        "app.engine.browser",
        "app.engine.searcher",
        "app.engine.daily_tasks",
        "app.engine.edge_browse",
        "app.engine.solvers",
        "app.engine.claimer",
        "data.keywords",
    ]
    for mod in hidden_imports:
        cmd.extend(["--hidden-import", mod])

    cmd.append(str(ROOT / "main.py"))

    print("Running PyInstaller:", " ".join(cmd))
    res = subprocess.run(cmd, cwd=str(ROOT))
    if res.returncode != 0:
        print("PyInstaller build failed with exit code:", res.returncode)
        sys.exit(res.returncode)

    exe_path = dist_dir / "MicrosoftRewardsDesktop.exe"
    if exe_path.exists():
        size_mb = exe_path.stat().st_size / (1024 * 1024)
        print(f"Build succeeded: {exe_path} ({size_mb:.2f} MB)")
    else:
        print("Build finished but .exe not found!")
        sys.exit(1)


if __name__ == "__main__":
    main()
