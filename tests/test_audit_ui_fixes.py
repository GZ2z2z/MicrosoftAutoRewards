# -*- coding: utf-8 -*-
"""
Unit and JS behavioral tests for UI/Bridge/Tray audit fixes:
1. DesktopBridge.set_ui_visible() + JS window.__setUiVisible() zero-idle tray polling.
2. Idle system flag caching (no repeated schtasks.exe / Registry / psutil probes on idle polls).
3. stop_run() only cancels scheduler cycle when cycle is actually active.
4. Coalescing latest-wins async Windows Task Scheduler sync + error surfacing.
5. save_settings section allowlist, exception safety, module validation, login pre-check, delete_account guards.
6. get_state() progress sanitization & _DEFAULT_DAILY_STATUS fields (daily_attempts / daily_limit_reached).
7. TrayManager callback exception safety, offloaded quit/run actions, and clean stop() thread join.
8. Frontend JS behavioral checks (via Node.js): daily_limit_reached UI, midnight rollover,
   null-safe snapshot rendering, normalizeEdgeMode, monotonic pollReqId, XSS numeric coercion.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import app.config as cfg_mod
from tests._helpers import isolated_config_env

ROOT_DIR = Path(__file__).resolve().parent.parent


class TestBridgeVisibilityAndIdleEfficiency(unittest.TestCase):
    def test_set_ui_visible_notifies_window_and_handles_exceptions(self):
        from app.ui.bridge import DesktopBridge

        bridge = DesktopBridge()
        # Safe when no window attached
        bridge.set_ui_visible(False)
        self.assertFalse(bridge._ui_visible)

        win = mock.MagicMock()
        bridge.set_window(win)
        bridge.set_ui_visible(False)
        self.assertFalse(bridge._ui_visible)
        win.evaluate_js.assert_called_with("window.__setUiVisible && window.__setUiVisible(false)")

        bridge.set_ui_visible(True)
        self.assertTrue(bridge._ui_visible)
        win.evaluate_js.assert_called_with("window.__setUiVisible && window.__setUiVisible(true)")

        # Safe if evaluate_js raises
        win.evaluate_js.side_effect = RuntimeError("webview closed")
        bridge.set_ui_visible(False)
        self.assertFalse(bridge._ui_visible)

    def test_get_state_caches_system_flags_and_refreshes_on_demand(self):
        from app.ui import bridge as bridge_mod

        with isolated_config_env():
            cfg_mod.load_config()
            b = bridge_mod.DesktopBridge()
            with (
                mock.patch.object(bridge_mod, "is_windows_task_installed", return_value=True) as m_task,
                mock.patch.object(bridge_mod, "is_startup_autostart", return_value=False) as m_start,
            ):
                s1 = b.get_state()
                s2 = b.get_state()
                s3 = b.get_state()
                self.assertTrue(s1["system"]["win_task_installed"])
                self.assertFalse(s1["system"]["startup_autostart"])
                self.assertEqual(m_task.call_count, 1, "Idle get_state polls must NOT repeatedly spawn schtasks.exe")
                self.assertEqual(m_start.call_count, 1, "Idle get_state polls must NOT repeatedly query Registry")
                self.assertEqual(s2["system"]["win_task_installed"], True)
                self.assertEqual(s3["system"]["startup_autostart"], False)

                # Explicit refresh_system_status re-probes both
                m_task.return_value = False
                m_start.return_value = True
                refreshed = b.refresh_system_status()
                self.assertTrue(refreshed["ok"])
                self.assertFalse(refreshed["win_task_installed"])
                self.assertTrue(refreshed["startup_autostart"])
                self.assertEqual(m_task.call_count, 2)
                self.assertEqual(m_start.call_count, 2)

                # Subsequent get_state uses refreshed cache
                s4 = b.get_state()
                self.assertFalse(s4["system"]["win_task_installed"])
                self.assertTrue(s4["system"]["startup_autostart"])
                self.assertEqual(m_task.call_count, 2)
                self.assertEqual(m_start.call_count, 2)

    def test_get_state_avoids_login_probe_when_no_sentinel_exists(self):
        from app.ui import bridge as bridge_mod
        from app.engine.orchestrator import RewardsOrchestrator

        with isolated_config_env():
            cfg_mod.load_config()
            b = bridge_mod.DesktopBridge()
            with (
                mock.patch.object(bridge_mod, "is_windows_task_installed", return_value=False),
                mock.patch.object(bridge_mod, "is_startup_autostart", return_value=False),
                mock.patch("app.engine.orchestrator.is_profile_logging_in") as m_prof_login,
            ):
                # Ensure no in-memory sessions exist
                bridge_mod.orchestrator._login_sessions.clear()
                state = b.get_state()
                self.assertFalse(state["accounts"][0]["logging_in"])
                m_prof_login.assert_not_called()
                # Confirm default daily_status exposes daily_attempts and daily_limit_reached
                ds = state["accounts"][0]["daily_status"]
                self.assertEqual(ds["daily_attempts"], 0)
                self.assertIs(ds["daily_limit_reached"], False)


class TestBridgeStopSyncAndGuards(unittest.TestCase):
    def test_stop_run_only_cancels_scheduler_cycle_when_active(self):
        from app.ui import bridge as bridge_mod

        b = bridge_mod.DesktopBridge()
        with (
            mock.patch.object(bridge_mod.scheduler_daemon, "is_cycle_active", return_value=False),
            mock.patch.object(bridge_mod.scheduler_daemon, "cancel_active_cycle") as m_cancel,
            mock.patch.object(bridge_mod.orchestrator, "request_stop") as m_stop,
        ):
            res = b.stop_run()
            self.assertTrue(res["ok"])
            m_cancel.assert_not_called()
            m_stop.assert_called_once()

        with (
            mock.patch.object(bridge_mod.scheduler_daemon, "is_cycle_active", return_value=True),
            mock.patch.object(bridge_mod.scheduler_daemon, "cancel_active_cycle") as m_cancel,
            mock.patch.object(bridge_mod.orchestrator, "request_stop") as m_stop,
        ):
            res = b.stop_run()
            self.assertTrue(res["ok"])
            m_cancel.assert_called_once()
            m_stop.assert_called_once()

    def test_save_settings_allowlists_sections_and_handles_write_errors(self):
        from app.ui import bridge as bridge_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            orig_accounts = list(cfg["accounts"])
            b = bridge_mod.DesktopBridge()

            # Attempt to inject disallowed top-level 'accounts' key via save_settings
            res = b.save_settings({
                "accounts": [{"id": "evil", "name": "Evil", "profile_dir": "C:/Windows"}],
                "ui": {"theme": "dark"},
            })
            self.assertTrue(res["ok"])
            reloaded = cfg_mod.load_config()
            self.assertEqual(reloaded["accounts"], orig_accounts)
            self.assertEqual(reloaded["ui"]["theme"], "dark")

            # Disk error returns clean {ok: False} instead of raising
            with mock.patch.object(bridge_mod, "update_config", side_effect=PermissionError("locked")):
                err_res = b.save_settings({"ui": {"theme": "light"}})
            self.assertFalse(err_res["ok"])
            self.assertIn("保存设置失败", err_res["message"])

    def test_async_win_task_sync_coalesces_latest_wins_and_surfaces_error(self):
        from app.ui import bridge as bridge_mod

        with isolated_config_env():
            cfg_mod.load_config()
            b = bridge_mod.DesktopBridge()
            calls = []
            gate = threading.Event()

            def fake_install(t):
                calls.append(("install", t))
                if len(calls) == 1:
                    gate.wait(timeout=2.0)
                return True, "ok"

            def fake_uninstall():
                calls.append(("uninstall", None))
                return False, "AccessDenied"

            with (
                mock.patch.object(bridge_mod, "install_windows_task_result", side_effect=fake_install),
                mock.patch.object(bridge_mod, "uninstall_windows_task_result", side_effect=fake_uninstall),
                mock.patch.object(bridge_mod, "is_windows_task_installed", return_value=False),
                mock.patch.object(bridge_mod, "is_startup_autostart", return_value=False),
            ):
                b._sync_windows_task_async(True, "08:00")
                time.sleep(0.05)  # Let worker pick up first request
                # Queue two rapid updates while first is blocked: middle ("09:00") should be coalesced away
                b._sync_windows_task_async(True, "09:00")
                b._sync_windows_task_async(False, "10:00")
                gate.set()

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    st = b.get_state()["system"]
                    if not st["task_syncing"]:
                        break
                    time.sleep(0.03)

                self.assertEqual(calls, [("install", "08:00"), ("uninstall", None)])
                st_final = b.get_state()["system"]
                self.assertFalse(st_final["task_syncing"])
                self.assertEqual(st_final["task_sync_error"], "AccessDenied")

    def test_get_state_sanitizes_stale_progress_on_run_boot(self):
        from app.ui import bridge as bridge_mod
        from app.engine.orchestrator import RewardsOrchestrator

        with isolated_config_env():
            cfg_mod.load_config()
            b = bridge_mod.DesktopBridge()
            stale_prog = {
                "running": True,
                "stage": "idle",
                "percent": 100,
                "detail": "已停止",
                "account_id": "old_acc",
            }
            with (
                mock.patch.object(bridge_mod, "is_windows_task_installed", return_value=False),
                mock.patch.object(bridge_mod, "is_startup_autostart", return_value=False),
                mock.patch.object(bridge_mod.orchestrator, "get_progress", return_value=stale_prog),
                mock.patch.object(RewardsOrchestrator, "running_account_id", new_callable=mock.PropertyMock, return_value="new_acc"),
            ):
                state = b.get_state()
                self.assertTrue(state["progress"]["running"])
                self.assertEqual(state["progress"]["stage"], "boot")
                self.assertEqual(state["progress"]["percent"], 0)
                self.assertEqual(state["progress"]["account_id"], "new_acc")
                self.assertEqual(state["running_account_id"], "new_acc")

    def test_run_module_validation_login_guard_and_delete_account_guards(self):
        from app.ui import bridge as bridge_mod
        from app.engine.orchestrator import RewardsOrchestrator

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "a1", "name": "A1", "email": "a1@e.com", "profile_dir": "profiles/a1", "enabled": True},
                {"id": "a2", "name": "A2", "email": "a2@e.com", "profile_dir": "profiles/a2", "enabled": True},
            ]
            cfg["active_account_id"] = "a1"
            cfg_mod.save_config(cfg)
            b = bridge_mod.DesktopBridge()

            # Invalid module rejected
            bad_mod = b.run_module("unknown_module")
            self.assertFalse(bad_mod["ok"])

            # Logging-in account rejected before spawning worker
            with (
                mock.patch.object(RewardsOrchestrator, "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch.object(bridge_mod.scheduler_daemon, "is_cycle_active", return_value=False),
                mock.patch.object(bridge_mod.orchestrator, "is_account_logging_in", return_value=True),
            ):
                res_run = b.run_all("a1")
                self.assertFalse(res_run["ok"])
                self.assertIn("登录", res_run["message"])

            # delete_account blocked when running_account_id matches (even if logger.progress is stale)
            with (
                mock.patch.object(RewardsOrchestrator, "is_running", new_callable=mock.PropertyMock, return_value=True),
                mock.patch.object(RewardsOrchestrator, "running_account_id", new_callable=mock.PropertyMock, return_value="a2"),
                mock.patch.object(bridge_mod.logger, "get_progress", return_value={"account_id": "a1"}),
            ):
                del_res = b.delete_account("a2")
                self.assertFalse(del_res["ok"])
                self.assertIn("正在执行", del_res["message"])

            # delete_account blocked when scheduler cycle is active
            with (
                mock.patch.object(RewardsOrchestrator, "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch.object(bridge_mod.scheduler_daemon, "is_cycle_active", return_value=True),
            ):
                del_res2 = b.delete_account("a2")
                self.assertFalse(del_res2["ok"])
                self.assertIn("定时调度", del_res2["message"])


class TestTrayManagerHardening(unittest.TestCase):
    def test_tray_callbacks_catch_exceptions_and_stop_joins_thread(self):
        from app.ui.tray import TrayManager

        quit_called = threading.Event()
        quit_thread_names = []

        def bad_show():
            raise RuntimeError("show failed")

        def run_all():
            raise RuntimeError("run_all failed")

        def on_quit():
            quit_thread_names.append(threading.current_thread().name)
            quit_called.set()

        tm = TrayManager(on_show=bad_show, on_run_all=run_all, on_quit=on_quit)
        # _safe_invoke must swallow exceptions
        tm._safe_invoke(bad_show, "show", offload=False)
        tm._safe_invoke(run_all, "run_all", offload=True)

        # Simulate running icon thread and verify stop() joins it
        stop_ev = threading.Event()

        class FakeIcon:
            def __init__(self):
                self.visible = False
                self.stopped = False

            def run(self, setup=None):
                if setup:
                    setup(self)
                stop_ev.wait(timeout=2.0)

            def stop(self):
                self.stopped = True
                stop_ev.set()

        fake_icon = FakeIcon()
        t = threading.Thread(target=tm._run_icon, args=(fake_icon,), name="FakeTray", daemon=True)
        tm._icon = fake_icon
        tm._thread = t
        t.start()
        time.sleep(0.05)

        tm._quit_clicked()
        self.assertTrue(fake_icon.stopped)
        self.assertFalse(t.is_alive(), "TrayManager.stop() should join the tray thread cleanly")
        self.assertTrue(quit_called.wait(timeout=1.5))
        self.assertNotEqual(quit_thread_names[0], "FakeTray", "on_quit should be offloaded from tray thread")


class TestFrontendUiContractsAndBehavior(unittest.TestCase):
    def test_static_ui_fixes_and_no_stale_background_fallback(self):
        html = (ROOT_DIR / "app" / "ui" / "web" / "index.html").read_text(encoding="utf-8")
        js = (ROOT_DIR / "app" / "ui" / "web" / "app.js").read_text(encoding="utf-8")
        css = (ROOT_DIR / "app" / "ui" / "web" / "styles.css").read_text(encoding="utf-8")

        self.assertIn(".badge-danger", css)
        self.assertNotIn("浏览器与接口", html)
        self.assertIn("浏览器与任务模块", html)
        self.assertIn('id="settingsDirtyBadge"', html)
        self.assertIn('id="btnResetSettings"', html)
        self.assertNotIn('|| "background_window"', js)
        self.assertIn("window.__setUiVisible", js)
        self.assertIn("daily_limit_reached", js)
        self.assertIn("callBridge", js)

    def test_app_js_runtime_behaviors_via_node(self):
        """Execute app.js in Node with a minimal DOM stub to verify rollover, limit UI, null-safety, visibility, and pollSeq."""
        js_path = (ROOT_DIR / "app" / "ui" / "web" / "app.js").resolve()
        html_path = (ROOT_DIR / "app" / "ui" / "web" / "index.html").resolve()
        html_ids = sorted(set(re.findall(r"""\bid=["']([^"']+)["']""", html_path.read_text(encoding="utf-8"))))

        node_script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

function makeEl(id) {{
  return {{
    id,
    tagName: id.startsWith("cfg") && id !== "cfgEdgeMode" ? "INPUT" : "DIV",
    type: "text",
    value: "",
    checked: false,
    disabled: false,
    textContent: "",
    innerHTML: "",
    title: "",
    style: {{}},
    childNodes: [],
    scrollHeight: 0,
    scrollTop: 0,
    clientHeight: 0,
    _attrs: {{}},
    _classes: new Set(),
    classList: {{
      add(c) {{ this._owner._classes.add(c); }},
      remove(c) {{ this._owner._classes.delete(c); }},
      toggle(c, force) {{
        if (force === undefined) {{
          if (this._owner._classes.has(c)) this._owner._classes.delete(c);
          else this._owner._classes.add(c);
        }} else if (force) this._owner._classes.add(c);
        else this._owner._classes.delete(c);
      }},
      contains(c) {{ return this._owner._classes.has(c); }},
    }},
    setAttribute(k, v) {{ this._attrs[k] = String(v); }},
    getAttribute(k) {{ return this._attrs[k] ?? null; }},
    addEventListener() {{}},
    appendChild(c) {{ this.childNodes.push(c); }},
    removeChild(c) {{ this.childNodes = this.childNodes.filter(x => x !== c); }},
    remove() {{}},
  }};
}}

const elements = {{}};
for (const id of {json.dumps(html_ids)}) {{
  const el = makeEl(id);
  el.classList._owner = el;
  elements[id] = el;
}}

let scheduledTimers = 0;
let clearedTimers = 0;
const bodyEl = makeEl("body");
bodyEl.classList._owner = bodyEl;

const sandbox = {{
  console,
  setTimeout(fn, ms) {{ scheduledTimers++; return scheduledTimers; }},
  clearTimeout(id) {{ if (id) clearedTimers++; }},
  document: {{
    hidden: false,
    activeElement: null,
    body: bodyEl,
    getElementById(id) {{ return elements[id] || null; }},
    querySelectorAll() {{ return []; }},
    createElement(tag) {{ const e = makeEl(tag); e.classList._owner = e; return e; }},
    addEventListener() {{}},
  }},
  window: {{
    addEventListener() {{}},
    confirm() {{ return true; }},
    pywebview: {{ api: null }},
  }},
}};
sandbox.globalThis = sandbox;
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(js_path))}, "utf8"), sandbox);

// 1) normalizeEdgeMode fallback
assert.strictEqual(sandbox.normalizeEdgeMode(""), "headless");
assert.strictEqual(sandbox.normalizeEdgeMode("invalid_mode"), "headless");
assert.strictEqual(sandbox.normalizeEdgeMode("BACKGROUND_WINDOW"), "background_window");
assert.strictEqual(sandbox.normalizeEdgeMode("visible"), "visible");

// 2) Midnight rollover: yesterday snapshot marks module cards & task details stale, hides quick claim
const todayIso = sandbox.localTodayIso();
sandbox.renderDashboard({{
  config: {{ schedule: {{ max_daily_attempts: 2 }} }},
  active_account: {{ id: "a1", name: "Acc1", email: "a1@e.com" }},
  daily_status: {{ date: "2020-01-01", completed: true, points: 500, streak: 3, gained: 100 }},
  progress: {{ running: false }},
  snapshot: {{
    timestamp: "2020-01-01 09:00:00",
    total_points: 500,
    streak_days: 3,
    claimable_points: 50,
    daily_set_current: 3,
    daily_set_target: 3,
    earn_daily_points_current: 30,
    earn_daily_points_max: 30,
    search: {{ current: 60, max_points: 60 }},
    mobile_checkin: {{ available: true, current: 1, target: 1, completed: true }},
    edge_browse: {{ available: true, current_min: 30, target_min: 30, completed: true }},
    all_completed: true,
    missing_tasks: [],
  }},
}});
assert.strictEqual(elements.heroOverall.textContent, "待今日检测");
assert.strictEqual(elements.heroClaimable.textContent, 0);
assert.strictEqual(elements.btnQuickClaim.classList.contains("hidden"), true);
assert.ok(!elements.modulesGrid.innerHTML.includes("badge-done"), "Yesterday snapshot must NOT show green completed badges");
assert.ok(elements.modulesGrid.innerHTML.includes("待今日检测"));

sandbox.renderTaskDetails({{
  snapshot: {{
    timestamp: "2020-01-01 09:00:00",
    daily_set_cards: [{{ title: "OldTask", completed: true }}],
    earn_daily_cards: [],
    punch_cards: [],
  }},
}});
assert.ok(elements.dailySetList.innerHTML.includes("昨日快照已过期"));

// 3) daily_limit_reached + last_error shown in Dashboard Hero & Accounts (and XSS coerced)
sandbox.renderDashboard({{
  config: {{ schedule: {{ max_daily_attempts: 2 }} }},
  active_account: {{ id: "a1", name: "Acc1", email: "a1@e.com" }},
  daily_status: {{
    date: todayIso,
    completed: false,
    daily_attempts: 2,
    daily_limit_reached: true,
    last_error: "账号未登录",
  }},
  progress: {{ running: false }},
  snapshot: {{
    timestamp: todayIso + " 10:00:00",
    total_points: null,
    missing_tasks: null,
    search: null,
    mobile_checkin: null,
    edge_browse: null,
  }},
}});
assert.strictEqual(elements.heroOverall.textContent, "今日已达上限");
assert.ok(elements.heroMissingSummary.textContent.includes("2/2"));
assert.ok(elements.heroMissingSummary.textContent.includes("账号未登录"));

sandbox.renderAccounts({{
  config: {{ active_account_id: "a1", schedule: {{ max_daily_attempts: 2 }} }},
  accounts: [{{
    id: "a1",
    name: "Acc1",
    email: "a1@e.com",
    profile_dir: "profiles/a1",
    enabled: true,
    oauth_ready: false,
    logging_in: false,
    daily_status: {{
      date: todayIso,
      completed: false,
      daily_attempts: 2,
      daily_limit_reached: true,
      last_error: "<img src=x onerror=alert(1)>",
      points: "<script>evil()</script>",
      streak: "7",
    }},
  }}],
}});
assert.ok(elements.accountsList.innerHTML.includes("badge-danger"));
assert.ok(elements.accountsList.innerHTML.includes("今日已达上限 (2/2)"));
assert.ok(!elements.accountsList.innerHTML.includes("<script>"));
assert.ok(!elements.accountsList.innerHTML.includes("<img src=x"));

// 4) __setUiVisible(false) clears polling timer and halts scheduling
let pollCalls = 0;
sandbox.window.pywebview.api = {{
  async get_state() {{ pollCalls++; return null; }},
}};
sandbox.startApiPolling();
const timersBeforeHide = scheduledTimers;
sandbox.window.__setUiVisible(false);
sandbox.scheduleNextPoll();
assert.strictEqual(scheduledTimers, timersBeforeHide, "Hidden UI must not schedule polling timers");
assert.ok(pollCalls >= 1);

console.log("NODE_UI_BEHAVIOR_OK");
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node behavioral check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("NODE_UI_BEHAVIOR_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
