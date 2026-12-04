# -*- coding: utf-8 -*-
"""
Offline/mocked tests for the 3 user-reported UX & reliability fixes:
1. UI layout/HTML/CSS/JS integrity (non-overlapping layout rules, cfgAutoRunOnLaunch, Stop button state)
2. No auto-run on GUI launch (auto_run_on_launch=False default, launch-skip protection, natural crossing & --silent-run)
3. Instant Stop button (<1.5s cancellation across browser, searcher, edge_browse, mobile_checkin, daemon, bridge, orchestrator)
"""

from __future__ import annotations

import ast
import json
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import app.config as cfg_mod
from app.models import DailySnapshot, SearchStatus
from tests._helpers import isolated_config_env

ROOT_DIR = Path(__file__).resolve().parent.parent


class TestUiLayoutAndStopButtonStatic(unittest.TestCase):
    def test_ui_layout_css_and_html_integrity(self):
        css = (ROOT_DIR / "app" / "ui" / "web" / "styles.css").read_text(encoding="utf-8")
        html = (ROOT_DIR / "app" / "ui" / "web" / "index.html").read_text(encoding="utf-8")
        js = (ROOT_DIR / "app" / "ui" / "web" / "app.js").read_text(encoding="utf-8")

        # Key anti-overlap CSS guards
        self.assertIn("minmax(0, 1fr)", css, "Grid layout must use minmax(0, 1fr) to prevent horizontal overflow")
        self.assertIn("min-width: 0", css, "Flex/grid children must include min-width: 0 to prevent squished text")
        self.assertIn("white-space: nowrap", css, "Buttons/badges must prevent multi-line Chinese text collision")

        # Launch protection toggle present in HTML & wired in JS
        self.assertIn('id="cfgAutoRunOnLaunch"', html)
        self.assertIn("cfgAutoRunOnLaunch", js)
        self.assertIn("auto_run_on_launch", js)

        # Stop button present & wired with immediate visual feedback
        self.assertIn('id="btnStop"', html)
        self.assertIn("正在停止", js)

        # Zero stray raw time.sleep in engine modules outside dedicated interruptible sleep helpers
        allowed_sleep_helpers = {"interruptible_sleep", "_interruptible_sleep", "_sleep_interruptible"}
        for rel in (
            "app/engine/browser.py",
            "app/engine/searcher.py",
            "app/engine/edge_browse.py",
            "app/engine/solvers.py",
            "app/engine/daily_tasks.py",
            "app/engine/claimer.py",
            "app/engine/mobile_checkin.py",
            "app/engine/inspector.py",
            "app/engine/orchestrator.py",
        ):
            src = (ROOT_DIR / rel).read_text(encoding="utf-8")
            tree = ast.parse(src)

            def _check_node(node: ast.AST, in_helper: bool = False):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    in_helper = node.name in allowed_sleep_helpers
                if not in_helper and isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if (
                        isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "time"
                        and node.func.attr == "sleep"
                    ):
                        self.fail(f"Raw blocking time.sleep() found in {rel} line {node.lineno}")
                for child in ast.iter_child_nodes(node):
                    _check_node(child, in_helper=in_helper)

            _check_node(tree)


class TestNoAutoRunOnLaunch(unittest.TestCase):
    def test_default_config_auto_run_on_launch_is_false(self):
        self.assertIs(cfg_mod.DEFAULT_CONFIG["schedule"].get("auto_run_on_launch"), False)

    def test_daemon_skips_catchup_when_launched_past_scheduled_time(self):
        from app.scheduler import daemon

        with isolated_config_env():
            d = daemon.DailySchedulerDaemon()
            sched = {
                "enabled": True,
                "time": "08:30",
                "random_jitter_min": 0,
                "auto_run_on_launch": False,
            }
            # Launched at 14:00 (after 08:30) -> must mark launch-skipped and stay idle
            afternoon = datetime(2026, 12, 4, 14, 0, 0)
            skipped = d._evaluate_launch_skip(sched, now=afternoon)
            self.assertTrue(skipped, "Launching past 08:30 with auto_run_on_launch=False must skip catch-up")
            self.assertTrue(d.should_skip_scheduled_tick(sched, now=datetime(2026, 12, 4, 14, 5, 0)))

            # Next day at 08:31 -> skip expires, daemon fires normally!
            tomorrow = datetime(2026, 12, 5, 8, 31, 0)
            self.assertFalse(d.should_skip_scheduled_tick(sched, now=tomorrow))

    def test_daemon_runs_when_crossing_scheduled_time_or_auto_run_enabled(self):
        from app.scheduler import daemon

        with isolated_config_env():
            d = daemon.DailySchedulerDaemon()
            sched = {
                "enabled": True,
                "time": "08:30",
                "random_jitter_min": 0,
                "auto_run_on_launch": False,
            }
            # Launched at 08:00 (BEFORE 08:30) -> NOT skipped; when clock crosses 08:30, fires normally
            morning = datetime(2026, 12, 4, 8, 0, 0)
            self.assertFalse(d._evaluate_launch_skip(sched, now=morning))
            self.assertFalse(d.should_skip_scheduled_tick(sched, now=datetime(2026, 12, 4, 8, 31, 0)))

            # With auto_run_on_launch=True -> launching at 14:00 does NOT skip
            sched_catchup = {**sched, "auto_run_on_launch": True}
            self.assertFalse(d._evaluate_launch_skip(sched_catchup, now=datetime(2026, 12, 4, 14, 0, 0)))
            self.assertFalse(d.should_skip_scheduled_tick(sched_catchup, now=datetime(2026, 12, 4, 14, 1, 0)))

    def test_daemon_reschedule_to_future_time_clears_launch_skip(self):
        from app.scheduler import daemon

        with isolated_config_env():
            d = daemon.DailySchedulerDaemon()
            sched_past = {"enabled": True, "time": "08:30", "random_jitter_min": 0, "auto_run_on_launch": False}
            self.assertTrue(d._evaluate_launch_skip(sched_past, now=datetime(2026, 12, 4, 14, 0, 0)))

            # User updates schedule time to 16:00 today -> launch skip clears!
            sched_future = {"enabled": True, "time": "16:00", "random_jitter_min": 0, "auto_run_on_launch": False}
            self.assertFalse(d.should_skip_scheduled_tick(sched_future, now=datetime(2026, 12, 4, 14, 5, 0)))
            self.assertFalse(d.should_skip_scheduled_tick(sched_future, now=datetime(2026, 12, 4, 16, 1, 0)))


class TestInstantStopAcrossAllLayers(unittest.TestCase):
    def test_browser_interruptible_sleep_wakes_immediately(self):
        from app.engine.browser import interruptible_sleep

        ev = threading.Event()
        threading.Timer(0.1, ev.set).start()
        t0 = time.monotonic()
        interrupted = interruptible_sleep(30.0, stop_event=ev)
        elapsed = time.monotonic() - t0
        self.assertTrue(interrupted)
        self.assertLess(elapsed, 1.0)

    def test_searcher_stops_within_1_5s_during_long_delay(self):
        from app.engine.searcher import BingSearcher

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://www.bing.com/"
        fake_driver.window_handles = ["h1"]
        fake_driver.current_window_handle = "h1"
        fake_driver.execute_script.return_value = "complete"

        box = mock.MagicMock()
        box.is_displayed.return_value = True
        box.is_enabled.return_value = True
        box.get_attribute.return_value = ""
        fake_driver.find_elements.side_effect = lambda by, val: [box] if "sb_form_q" in str(val) else []

        fake_insp = mock.MagicMock()
        st = SearchStatus(current=0, max_points=60, pts_per_search=3, source="api_getuserinfo")
        stop_ev = threading.Event()
        threading.Timer(0.25, stop_ev.set).start()

        with (
            mock.patch("random.random", return_value=0.99),
            mock.patch("app.engine.searcher.get_search_keywords", side_effect=lambda account_id, count, **kw: [f"词{i}" for i in range(count)]),
            mock.patch("app.engine.searcher.native_click", return_value=True),
            mock.patch("app.engine.searcher.simulate_scroll", return_value=None),
        ):
            t0 = time.monotonic()
            BingSearcher(fake_driver, fake_insp).perform_searches(
                min_delay=30.0,
                max_delay=45.0,
                stop_event=stop_ev,
                pre_search_status=st,
                account_id="stop_acc",
            )
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 1.5, f"Searcher took {elapsed:.2f}s to stop during 30-45s delay")

    def test_edge_browse_stops_within_1_5s_during_long_reading_pause(self):
        from app.engine import edge_browse

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://www.msn.cn/zh-cn"
        fake_driver.window_handles = ["h1", "h2"]
        fake_driver.current_window_handle = "h1"
        fake_driver.capabilities = {}
        fake_driver.execute_script.return_value = "complete"

        fake_insp = mock.MagicMock()
        stop_ev = threading.Event()
        threading.Timer(0.25, stop_ev.set).start()

        with (
            mock.patch.object(edge_browse, "send_browser_to_background"),
            mock.patch.object(edge_browse, "simulate_scroll"),
        ):
            t0 = time.monotonic()
            res = edge_browse.run_edge_30min_browsing(
                fake_driver,
                fake_insp,
                stop_event=stop_ev,
                initial_tile={"current": 5, "target": 30},
            )
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 1.5, f"edge_browse took {elapsed:.2f}s to stop")
        self.assertFalse(res.get("completed"))

    def test_bridge_stop_run_and_daemon_cancel_active_cycle(self):
        from app.scheduler import daemon
        from app.ui.bridge import DesktopBridge
        from app.engine.orchestrator import RewardsOrchestrator

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc1", "name": "A1", "email": "a1@e.com", "profile_dir": "profiles/acc1", "enabled": True},
                {"id": "acc2", "name": "A2", "email": "a2@e.com", "profile_dir": "profiles/acc2", "enabled": True},
            ]
            cfg["schedule"]["enabled"] = True
            cfg["schedule"]["account_gap_min"] = 15
            cfg["schedule"]["account_gap_max"] = 15
            cfg_mod.save_config(cfg)

            bridge = DesktopBridge()
            state_during_gap = {}

            def fake_run(account_id, silent=True):
                def _stop_during_gap():
                    time.sleep(0.25)
                    # Verify get_state reports running=True during inter-account gap so Stop button stays clickable!
                    state_during_gap.update(bridge.get_state())
                    res = bridge.stop_run()
                    state_during_gap["stop_res"] = res

                threading.Thread(target=_stop_during_gap, daemon=True).start()

            with (
                mock.patch.object(daemon, "_quick_network_ok", return_value=True),
                mock.patch.object(RewardsOrchestrator, "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch.object(daemon.orchestrator, "is_account_logging_in", return_value=False),
                mock.patch.object(daemon.orchestrator, "run_pipeline", side_effect=fake_run),
                mock.patch.object(daemon.orchestrator, "request_stop") as mock_req_stop,
            ):
                t0 = time.monotonic()
                daemon.run_scheduled_cycle(force=True)
                elapsed = time.monotonic() - t0

            self.assertLess(elapsed, 1.5, f"Daemon cycle gap took {elapsed:.2f}s to cancel")
            self.assertTrue(
                (state_during_gap.get("progress") or {}).get("running"),
                "bridge.get_state() must report progress.running=True during inter-account cooldown wait!",
            )
            self.assertTrue((state_during_gap.get("stop_res") or {}).get("ok"))
            mock_req_stop.assert_called_once()
            # Reset manual cancel date so other tests aren't affected
            daemon.scheduler_daemon._manual_cancel_date = None

    def test_orchestrator_request_stop_aborts_driver_and_preserves_status(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_stop", "name": "Stop", "email": "s@e.com", "profile_dir": "profiles/acc_stop", "enabled": True}
            ]
            cfg["active_account_id"] = "acc_stop"
            cfg["browser"]["edge_browse_mode"] = "background_window"
            cfg["browser"]["headless_for_tasks"] = False
            cfg_mod.save_config(cfg)

            # Seed existing same-day status so we verify stop does NOT corrupt or wipe it
            prev_snap = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d 09:00:00"),
                account_id="acc_stop",
                total_points=4321,
                streak_days=12,
                all_completed=False,
                missing_tasks=["必应搜索 (0/60 分)"],
            )
            orch_mod._save_account_status("acc_stop", prev_snap, gained=40)

            orch = orch_mod.RewardsOrchestrator()
            aborted_event = threading.Event()

            class BlockingDriver:
                def quit(self):
                    aborted_event.set()

            fake_drv = BlockingDriver()

            def blocking_is_logged_in(navigate=True):
                # Trigger request_stop while blocked inside Selenium call
                threading.Timer(0.15, orch.request_stop).start()
                aborted_event.wait(timeout=2.0)
                raise RuntimeError("WebDriver forcibly closed by stop")

            fake_insp = mock.MagicMock()
            fake_insp.is_logged_in.side_effect = blocking_is_logged_in

            with (
                mock.patch.object(orch_mod, "create_driver", return_value=fake_drv),
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_insp),
                mock.patch.object(orch_mod, "cleanup_driver_process", side_effect=lambda d: d.quit()),
                mock.patch.object(orch_mod, "release_profile_locks"),
            ):
                t0 = time.monotonic()
                res = orch.run_pipeline(account_id="acc_stop", modules=["bing_search"], silent=False)
                elapsed = time.monotonic() - t0

            self.assertIsNone(res)
            self.assertLess(elapsed, 1.5, f"Orchestrator took {elapsed:.2f}s to abort blocked driver")
            self.assertTrue(aborted_event.is_set(), "request_stop() must actively abort active driver")
            st = orch_mod.load_account_status("acc_stop")
            self.assertEqual(st["points"], 4321, "Manual stop must preserve existing same-day points")
            self.assertEqual(st["gained"], 40, "Manual stop must preserve existing same-day gained")
            self.assertEqual(st["streak"], 12, "Manual stop must preserve existing same-day streak")

    def test_orchestrator_phase0_to_phase1_gap_stops_within_1_5s(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_gap", "name": "Gap", "email": "g@e.com", "profile_dir": "profiles/acc_gap", "enabled": True}
            ]
            cfg["active_account_id"] = "acc_gap"
            cfg_mod.save_config(cfg)

            orch = orch_mod.RewardsOrchestrator()

            def fake_mob(**kwargs):
                threading.Timer(0.2, orch.request_stop).start()
                return {"available": True, "completed": True, "skipped": False, "read_to_earn_checked": True}

            with (
                mock.patch.object(orch_mod, "fetch_web_rewards_info", return_value=None),
                mock.patch.object(orch_mod, "run_mobile_checkin", side_effect=fake_mob),
                mock.patch("random.uniform", return_value=14.0),
                mock.patch.object(orch_mod, "create_driver", side_effect=AssertionError("Must NOT open Edge after stop in Phase 0->1 gap!")),
            ):
                t0 = time.monotonic()
                res = orch.run_pipeline(account_id="acc_gap", modules=["mobile_checkin", "bing_search"], silent=False)
                elapsed = time.monotonic() - t0

            self.assertIsNone(res)
            self.assertLess(elapsed, 1.5, f"Phase 0->1 gap took {elapsed:.2f}s to stop")


if __name__ == "__main__":
    unittest.main()
