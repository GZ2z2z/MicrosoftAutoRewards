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
    ]

    # Collect selenium Python submodules + Windows-only selenium-manager and JS helpers
    # (avoids bundling ~10+ MB of non-Windows Linux/macOS selenium-manager binaries).
    selenium_spec = importlib.util.find_spec("selenium")
    if selenium_spec is not None and selenium_spec.submodule_search_locations:
        sel_root = Path(next(iter(selenium_spec.submodule_search_locations))).resolve()
        cmd.extend(["--collect-submodules", "selenium"])
        win_mgr = sel_root / "webdriver" / "common" / "windows" / "selenium-manager.exe"
        if win_mgr.exists():
            cmd.extend(["--add-binary", f"{win_mgr};selenium/webdriver/common/windows"])
        for js_dir in (sel_root / "webdriver" / "remote", sel_root / "webdriver" / "common"):
            if js_dir.exists():
                rel_dest = f"selenium/{js_dir.relative_to(sel_root).as_posix()}"
                for js_file in sorted(js_dir.glob("*.js")):
                    cmd.extend(["--add-data", f"{js_file};{rel_dest}"])
    else:
        cmd.extend(["--collect-all", "selenium"])

    if importlib.util.find_spec("curl_cffi") is not None:
        cmd.extend(["--collect-all", "curl_cffi"])
        cmd.extend(["--hidden-import", "curl_cffi", "--hidden-import", "curl_cffi.requests"])
    else:
        print(
            "[WARNING] curl_cffi is not installed in the current Python environment; "
            "the built .exe will fall back to requests.Session (without Chrome TLS impersonation). "
            "Install curl_cffi (`pip install curl_cffi`) before release builds.",
            file=sys.stderr,
        )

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
