# -*- coding: utf-8 -*-
"""Static analysis, syntax validation, and anti-risk-control regression audits."""

from __future__ import annotations

import ast
import py_compile
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent


def _iter_python_files() -> list[Path]:
    files: list[Path] = []
    for sub in ("app", "data"):
        base = ROOT_DIR / sub
        if base.exists():
            for p in sorted(base.rglob("*.py")):
                if "__pycache__" not in p.parts:
                    files.append(p)
    for top in ("main.py", "build_exe.py"):
        p = ROOT_DIR / top
        if p.exists():
            files.append(p)
    return files


class TestSyntaxAndCompilation(unittest.TestCase):
    def test_all_python_files_compile(self):
        py_files = _iter_python_files()
        self.assertGreater(len(py_files), 10, "Expected project Python files to exist")
        failures = []
        for path in py_files:
            try:
                py_compile.compile(str(path), doraise=True)
            except Exception as exc:
                failures.append(f"{path.relative_to(ROOT_DIR)}: {exc}")
        self.assertEqual(failures, [], f"py_compile failures:\n" + "\n".join(failures))

    def test_app_js_syntax(self):
        js_path = ROOT_DIR / "app" / "ui" / "web" / "app.js"
        self.assertTrue(js_path.exists(), "app/ui/web/app.js must exist")
        proc = subprocess.run(
            ["node", "--check", str(js_path)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"node --check failed on app.js:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}",
        )


class TestAntiRiskControlStaticAudit(unittest.TestCase):
    def _read(self, rel_path: str) -> str:
        p = ROOT_DIR / rel_path
        self.assertTrue(p.exists(), f"Missing expected file: {rel_path}")
        return p.read_text(encoding="utf-8")

    def test_browser_stealth_audit(self):
        src = self._read("app/engine/browser.py")
        forbidden_tokens = [
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-popup-blocking",
            "--disable-extensions",
            "--disable-component-extensions-with-background-pages",
            "Edg/133.0.0.0",
            "-2400",
        ]
        for token in forbidden_tokens:
            self.assertNotIn(
                token,
                src,
                f"Forbidden bot/offscreen fingerprint found in browser.py: {token}",
            )
        self.assertNotRegex(
            src,
            r"Object\.defineProperty\s*\(\s*navigator\s*,\s*['\"]webdriver['\"]",
            "Must NOT use detectable own-property navigator.webdriver spoofing",
        )
        self.assertNotRegex(
            src,
            r"Object\.defineProperty\s*\(\s*document\s*,\s*['\"](hidden|visibilityState)['\"]",
            "Must NOT use detectable own-property document.hidden/visibilityState spoofing",
        )

    def test_mobile_checkin_no_country_probing_or_app_switching(self):
        src = self._read("app/engine/mobile_checkin.py")
        self.assertNotIn(
            "BingAndroid",
            src,
            "mobile_checkin.py must NOT switch from SAAndroid to BingAndroid",
        )
        self.assertNotIn(
            "get_mobile_app_tile",
            src,
            "mobile_checkin.py must NOT call redundant inspector.get_mobile_app_tile() DOM reloads",
        )
        self.assertNotIn(
            "ip_country",
            src,
            "mobile_checkin.py must NOT contain multi-country probing variables like ip_country",
        )
        self.assertNotIn(
            "shop_country",
            src,
            "mobile_checkin.py must NOT contain multi-country probing variables like shop_country",
        )
        # Ensure oauth20_token.srf is not called via bare requests.post/requests.get
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if (
                    isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "requests"
                    and node.func.attr in ("get", "post", "head", "put")
                ):
                    self.fail(
                        f"mobile_checkin.py line {node.lineno}: bare requests.{node.func.attr}() "
                        "leaks python-requests UA; use create_http_session() instead"
                    )

    def test_edge_browse_no_synthetic_focus_events(self):
        src = self._read("app/engine/edge_browse.py")
        self.assertNotRegex(
            src,
            r"dispatchEvent\s*\(",
            "edge_browse.py must NOT dispatch synthetic focus/visibilitychange events",
        )

    def test_win_task_preserves_edge_wallet_and_shopping(self):
        from app.scheduler import win_task

        src = self._read("app/scheduler/win_task.py")
        # Check the actual disposable cache list & AST (comments/docstrings may explain preservation)
        relpaths = getattr(win_task, "_DISPOSABLE_CACHE_RELPATHS", ())
        flat_names = [part for parts in relpaths for part in (parts if isinstance(parts, (tuple, list)) else (parts,))]
        self.assertNotIn("Edge Wallet", flat_names, "win_task must NEVER delete Edge Wallet")
        self.assertNotIn("Edge Shopping", flat_names, "win_task must NEVER delete Edge Shopping")
        self.assertIn(
            "-EncodedCommand",
            src,
            "win_task.py should pass PowerShell scripts via -EncodedCommand",
        )

    def test_daemon_no_requests_head_to_bing(self):
        src = self._read("app/scheduler/daemon.py")
        self.assertNotRegex(
            src,
            r"requests\.head\s*\(",
            "daemon.py must NOT use requests.head() (leaks python-requests UA to Bing)",
        )

    def test_main_no_abrupt_os_exit(self):
        src = self._read("main.py")
        self.assertNotIn(
            "os._exit",
            src,
            "main.py must use graceful shutdown instead of abrupt os._exit()",
        )

    def test_app_js_xss_and_date_guard(self):
        src = self._read("app/ui/web/app.js")
        # escapeHtml should escape single quote (')
        m = re.search(r"function\s+escapeHtml\s*\([^)]*\)\s*\{([\s\S]*?)\n\}", src)
        self.assertIsNotNone(m, "escapeHtml function not found in app.js")
        body = m.group(1)
        self.assertTrue(
            "&#39;" in body or "&#x27;" in body or "\\'" in body or "'" in body,
            f"escapeHtml must escape single quotes: {body}",
        )
        self.assertTrue(
            "&#92;" in body or "&#x5c;" in body or "\\\\" in body,
            f"escapeHtml must escape backslashes: {body}",
        )
        # Today-date check for stale yesterday badges
        self.assertRegex(
            src,
            r"(localTodayIso|todayIso|getFullYear)",
            "app.js must check today's local date before rendering daily completed/gained badges",
        )
        # Ensure renderAccounts does not inject inline onclick= with account id
        m_acc = re.search(r"function\s+renderAccounts\s*\([^)]*\)\s*\{([\s\S]*?)\n\}", src)
        if m_acc:
            acc_body = m_acc.group(1)
            self.assertNotRegex(
                acc_body,
                r"\bon(click|change)\s*=",
                "renderAccounts() must use data-* attributes + delegated listeners, not inline onclick/onchange",
            )


if __name__ == "__main__":
    unittest.main()
