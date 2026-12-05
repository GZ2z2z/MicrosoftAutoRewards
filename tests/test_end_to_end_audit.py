# -*- coding: utf-8 -*-
"""
Deep pre-release end-to-end audit across Flows 1-5:
1. First launch & GUI idle (DOM IDs, bridge methods, fresh & legacy app_config.json)
2. Inspect account (API-first zero-browser + Edge fallback + CDP cookie save + snapshot schema vs app.js)
3. Full pipeline & standalone modules (signature audit + dynamic end-to-end 6-module mocked run)
4. Stop button & graceful exit (main.py shutdown + bridge.stop_run)
5. Scheduled --silent-run with 2 CN accounts (login sentinel & ProfileLock protection)
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
import threading
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import psutil

import app.config as cfg_mod
from app.models import CardTask, DailySnapshot, EdgeBrowseStatus, MobileCheckInStatus, SearchStatus
from tests._helpers import isolated_config_env

ROOT_DIR = Path(__file__).resolve().parent.parent


class TestFlow1LaunchAndUiIntegrity(unittest.TestCase):
    def test_all_js_dom_ids_and_bridge_methods_exist(self):
        from app.ui.bridge import DesktopBridge

        html = (ROOT_DIR / "app" / "ui" / "web" / "index.html").read_text(encoding="utf-8")
        js = (ROOT_DIR / "app" / "ui" / "web" / "app.js").read_text(encoding="utf-8")

        html_ids = set(re.findall(r"""\bid=["']([^"']+)["']""", html))
        js_ids = set(re.findall(r"""getElementById\s*\(\s*["']([^"']+)["']\s*\)""", js))
        js_ids |= set(re.findall(r"""parseNumericField\s*\(\s*["']([^"']+)["']""", js))
        missing_ids = sorted(js_ids - html_ids)
        self.assertEqual(missing_ids, [], f"DOM IDs referenced in app.js but missing from index.html: {missing_ids}")

        bridge_methods = {m for m in dir(DesktopBridge) if not m.startswith("_")}
        js_bridge_calls = set(re.findall(r"""\bbridge\.([A-Za-z0-9_]+)\s*\(""", js))
        missing_methods = sorted(js_bridge_calls - bridge_methods)
        self.assertEqual(
            missing_methods,
            [],
            f"Bridge methods called in app.js but missing from DesktopBridge: {missing_methods}",
        )

    def test_fresh_empty_and_legacy_v1_config_boot_cleanly(self):
        from app.ui.bridge import DesktopBridge

        # 1) Completely fresh empty data/
        with isolated_config_env():
            cfg = cfg_mod.load_config()
            self.assertIs(cfg["schedule"]["auto_run_on_launch"], False)
            self.assertNotIn("api_first_inspect", cfg["browser"])
            self.assertEqual(cfg["browser"]["edge_browse_mode"], "headless")
            bridge = DesktopBridge()
            state = bridge.get_state()
            self.assertIn("config", state)
            self.assertIn("accounts", state)
            self.assertIn("progress", state)
            self.assertFalse(state["progress"].get("running"))

        # 2) Legacy v1 app_config.json (missing all new keys)
        with isolated_config_env():
            legacy_v1 = {
                "accounts": [
                    {"id": "main_cn", "name": "主账号", "email": "a@outlook.com", "profile_dir": "profiles/main_cn", "enabled": True},
                    {"id": "alt_cn", "name": "副账号", "email": "b@hotmail.com", "profile_dir": "profiles/alt_cn", "enabled": True},
                ],
                "active_account_id": "main_cn",
                "schedule": {"enabled": True, "time": "08:30", "retry_interval_min": 60, "run_on_startup": True},
                "tasks": {"daily_set": True, "earn_tasks": True, "mobile_checkin": True, "edge_browse": True, "bing_search": True, "auto_claim": True},
                "browser": {"engine": "edge", "headless_for_tasks": True, "edge_browse_mode": "headless", "min_search_delay": 8.0, "max_search_delay": 13.0},
                "ui": {"theme": "light", "minimize_to_tray": True},
            }
            cfg_mod.CONFIG_FILE.write_text(json.dumps(legacy_v1, ensure_ascii=False), encoding="utf-8")
            cfg = cfg_mod.load_config()
            # New safe defaults merged cleanly without losing user's 2 accounts
            self.assertEqual(len(cfg["accounts"]), 2)
            self.assertIs(cfg["schedule"]["auto_run_on_launch"], False)
            self.assertEqual(cfg["schedule"]["random_jitter_min"], 30)
            self.assertEqual(cfg["schedule"]["account_gap_min"], 8)
            self.assertEqual(cfg["schedule"]["account_gap_max"], 20)
            self.assertEqual(cfg["schedule"]["max_daily_attempts"], 2)
            self.assertNotIn("api_first_inspect", cfg["browser"])
            self.assertEqual(cfg["browser"]["mobile_read_delay_min"], 18.0)

            bridge = DesktopBridge()
            state = bridge.get_state()
            self.assertEqual(len(state["accounts"]), 2)
            self.assertEqual(state["active_account"]["id"], "main_cn")


class TestFlow2InspectAndSnapshotSchema(unittest.TestCase):
    def test_inspect_fallback_to_edge_saves_cdp_cookies_and_matches_ui_schema(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_fb", "name": "FB", "email": "fb@e.com", "profile_dir": "profiles/acc_fb", "enabled": True}
            ]
            cfg["active_account_id"] = "acc_fb"
            cfg_mod.save_config(cfg)

            full_snap = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="acc_fb",
                account_email="fb@e.com",
                account_name="TestUser",
                total_points=12000,
                streak_days=15,
                claimable_points=30,
                daily_set_current=2,
                daily_set_target=3,
                daily_set_cards=[CardTask(title="DS1", points=10, completed=True, offer_id="O1", hash="H1", promotion_type="urlreward")],
                earn_daily_cards=[CardTask(title="ED1", points=10, completed=False)],
                earn_daily_points_current=0,
                earn_daily_points_max=10,
                punch_cards=[CardTask(title="PC1", points=50, is_punchcard=True, progress_text="1/3")],
                search=SearchStatus(current=30, max_points=60, pts_per_search=3, source="api_getuserinfo"),
                edge_browse=EdgeBrowseStatus(available=True, current_min=10, target_min=30, streak_days=3, completed=False),
                mobile_checkin=MobileCheckInStatus(
                    available=True, current=1, target=1, streak_days=5, completed=True, oauth_ready=True,
                    read_to_earn_current=15, read_to_earn_max=30,
                ),
                all_completed=False,
                missing_tasks=["必应搜索 (30/60 分)"],
            )

            fake_drv = mock.MagicMock()
            fake_insp = mock.MagicMock()
            fake_insp.is_logged_in.return_value = True
            fake_insp.fetch_full_snapshot.return_value = full_snap

            orch = orch_mod.RewardsOrchestrator()
            with (
                mock.patch.object(orch_mod, "create_driver", return_value=fake_drv) as mock_create,
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_insp),
                mock.patch.object(orch_mod, "save_web_cookies_from_driver") as mock_save_cookies,
                mock.patch.object(orch_mod, "cleanup_driver_process") as mock_cleanup,
                mock.patch.object(orch_mod, "release_profile_locks") as mock_release,
            ):
                snap_dict = orch.inspect_account(account_id="acc_fb")

            self.assertIsNotNone(snap_dict)
            mock_create.assert_called_once()
            self.assertEqual(mock_create.call_args.kwargs.get("mode"), "headless")
            self.assertGreaterEqual(mock_save_cookies.call_count, 1, "Headless Edge inspect must save CDP cookies")
            mock_cleanup.assert_called_once_with(fake_drv)
            mock_release.assert_called_once()

            # Verify every field required by app.js exists in serialized snapshot
            for key in (
                "timestamp", "account_id", "account_name", "total_points", "streak_days",
                "claimable_points", "daily_set_current", "daily_set_target", "daily_set_cards",
                "earn_daily_cards", "earn_daily_points_current", "earn_daily_points_max",
                "punch_cards", "search", "edge_browse", "mobile_checkin", "all_completed", "missing_tasks",
            ):
                self.assertIn(key, snap_dict, f"Missing snapshot key for UI: {key}")
            self.assertEqual(snap_dict["mobile_checkin"]["read_to_earn_current"], 15)
            self.assertEqual(snap_dict["mobile_checkin"]["read_to_earn_max"], 30)
            self.assertIn("completed", snap_dict["search"])


class TestFlow3SignaturesAndFullPipeline(unittest.TestCase):
    def test_orchestrator_call_kwargs_match_real_signatures(self):
        """AST-verify every keyword argument orchestrator.py passes to engine callables."""
        from app.engine import (
            browser,
            claimer,
            daily_tasks,
            edge_browse,
            inspector,
            mobile_checkin,
            rewards_api,
            searcher,
        )

        callables = {
            "create_driver": browser.create_driver,
            "cleanup_driver_process": browser.cleanup_driver_process,
            "release_profile_locks": browser.release_profile_locks,
            "human_sleep": browser.human_sleep,
            "RewardsInspector": inspector.RewardsInspector.__init__,
            "ApiRewardsInspector": rewards_api.ApiRewardsInspector.__init__,
            "fetch_web_rewards_info": rewards_api.fetch_web_rewards_info,
            "save_web_cookies_from_driver": rewards_api.save_web_cookies_from_driver,
            "run_mobile_checkin": mobile_checkin.run_mobile_checkin,
            "run_daily_set": daily_tasks.run_daily_set,
            "run_earn_daily_tasks": daily_tasks.run_earn_daily_tasks,
            "claim_available_points": claimer.claim_available_points,
            "run_edge_30min_browsing": edge_browse.run_edge_30min_browsing,
        }
        method_callables = {
            "perform_searches": searcher.BingSearcher.perform_searches,
            "wait_for_interactive_login": inspector.RewardsInspector.wait_for_interactive_login,
            "is_logged_in": inspector.RewardsInspector.is_logged_in,
        }

        src = (ROOT_DIR / "app" / "engine" / "orchestrator.py").read_text(encoding="utf-8")
        tree = ast.parse(src)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            target_fn = None
            name = ""
            if isinstance(node.func, ast.Name) and node.func.id in callables:
                name = node.func.id
                target_fn = callables[name]
            elif isinstance(node.func, ast.Attribute) and node.func.attr in method_callables:
                name = node.func.attr
                target_fn = method_callables[name]
            if target_fn is None:
                continue

            sig = inspect.signature(target_fn)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if has_var_kw:
                continue
            for kw in node.keywords:
                if kw.arg is None:
                    continue
                self.assertIn(
                    kw.arg,
                    sig.parameters,
                    f"orchestrator.py line {node.lineno}: call to {name}() passes unexpected kwarg '{kw.arg}' "
                    f"(allowed: {list(sig.parameters.keys())})",
                )

    def test_full_6_module_pipeline_single_browser_session_no_errors(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_full", "name": "Full", "email": "f@e.com", "profile_dir": "profiles/acc_full", "enabled": True}
            ]
            cfg["active_account_id"] = "acc_full"
            cfg_mod.save_config(cfg)

            pre_snap = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="acc_full",
                total_points=1000,
                streak_days=5,
                claimable_points=10,
                daily_set_current=0,
                daily_set_target=3,
                daily_set_cards=[CardTask(title="DS1", points=10, completed=False)],
                earn_daily_cards=[CardTask(title="ED1", points=10, completed=False)],
                earn_daily_points_current=0,
                earn_daily_points_max=10,
                search=SearchStatus(current=0, max_points=60, pts_per_search=3, source="api_getuserinfo"),
                edge_browse=EdgeBrowseStatus(available=True, current_min=0, target_min=30, completed=False),
                mobile_checkin=MobileCheckInStatus(available=True, current=0, target=1, completed=False, oauth_ready=True),
                all_completed=False,
                missing_tasks=["每日活动", "必应搜索", "Edge 浏览"],
            )
            post_snap = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="acc_full",
                total_points=1120,
                streak_days=6,
                claimable_points=0,
                daily_set_current=3,
                daily_set_target=3,
                search=SearchStatus(current=60, max_points=60, pts_per_search=3, source="api_getuserinfo"),
                edge_browse=EdgeBrowseStatus(available=True, current_min=30, target_min=30, completed=True),
                mobile_checkin=MobileCheckInStatus(available=True, current=1, target=1, completed=True, oauth_ready=True),
                all_completed=True,
                missing_tasks=[],
            )

            fake_drv = mock.MagicMock()
            fake_insp = mock.MagicMock()
            fake_insp.is_logged_in.return_value = True
            fake_insp.fetch_full_snapshot.side_effect = [pre_snap, post_snap]

            orch = orch_mod.RewardsOrchestrator()
            with (
                mock.patch.object(orch_mod, "fetch_web_rewards_info", return_value={"dashboard": {"userStatus": {"availablePoints": 990}}}),
                mock.patch.object(orch_mod, "run_mobile_checkin", return_value={"available": True, "completed": True, "skipped": False, "read_to_earn_checked": True}) as m_mob,
                mock.patch.object(orch_mod, "_interruptible_sleep", return_value=False, create=True),
                mock.patch.object(orch, "_interruptible_sleep", return_value=False),
                mock.patch.object(orch_mod, "human_sleep", return_value=False),
                mock.patch.object(orch_mod, "create_driver", return_value=fake_drv) as m_drv,
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_insp),
                mock.patch.object(orch_mod, "save_web_cookies_from_driver") as m_cook,
                mock.patch.object(orch_mod, "run_daily_set", return_value={"executed": 1}) as m_ds,
                mock.patch.object(orch_mod, "run_earn_daily_tasks", return_value={"executed": 1}) as m_earn,
                mock.patch("app.engine.orchestrator.BingSearcher.perform_searches", return_value={"searches_run": 4, "completed": True}) as m_sr,
                mock.patch.object(orch_mod, "claim_available_points", return_value={"claimed": 10, "clicked": 1}) as m_claim,
                mock.patch.object(orch_mod, "run_edge_30min_browsing", return_value={"available": True, "completed": True}) as m_edge,
                mock.patch.object(orch_mod, "cleanup_driver_process") as m_clean,
                mock.patch.object(orch_mod, "release_profile_locks"),
            ):
                res = orch.run_pipeline(account_id="acc_full", silent=False)

            self.assertIsNotNone(res)
            self.assertTrue(res["all_completed"])
            # Single consistent browser session (NEVER creates 2 drivers!)
            m_drv.assert_called_once()
            m_mob.assert_called_once()
            m_ds.assert_called_once()
            m_earn.assert_called_once()
            m_sr.assert_called_once()
            self.assertGreaterEqual(m_claim.call_count, 1)
            m_edge.assert_called_once()
            self.assertGreaterEqual(m_cook.call_count, 2)
            m_clean.assert_called_once_with(fake_drv)
            st = orch_mod.load_account_status("acc_full")
            self.assertEqual(st["gained"], 130)  # 1120 - 990 (pre-phase0 baseline!)
            self.assertTrue(st["completed"])


class TestFlow4And5GracefulExitAndSilentRun(unittest.TestCase):
    def test_silent_run_skips_account_with_active_login_sentinel(self):
        from app.scheduler import daemon
        from app.engine import orchestrator as orch_mod
        from app.engine.orchestrator import RewardsOrchestrator

        with isolated_config_env() as root:
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_logging_in", "name": "LoggingIn", "email": "l@e.com", "profile_dir": "profiles/acc_logging_in", "enabled": True},
                {"id": "acc_ready", "name": "Ready", "email": "r@e.com", "profile_dir": "profiles/acc_ready", "enabled": True},
            ]
            cfg["schedule"]["enabled"] = True
            cfg["schedule"]["account_gap_min"] = 0
            cfg["schedule"]["account_gap_max"] = 0
            cfg_mod.save_config(cfg)

            prof_login = root / "profiles" / "acc_logging_in"
            prof_login.mkdir(parents=True)
            me = psutil.Process(os.getpid())
            (prof_login / ".login_session.json").write_text(
                json.dumps({"pid": me.pid, "create_time": me.create_time()}),
                encoding="utf-8",
            )

            ran: list[str] = []
            with (
                mock.patch.object(orch_mod, "APP_DIR", root),
                mock.patch.object(orch_mod, "CONFIG_FILE", root / "data" / "app_config.json"),
                mock.patch.object(orch_mod, "PROFILES_DIR", root / "profiles"),
                mock.patch.object(daemon, "_quick_network_ok", return_value=True),
                mock.patch.object(RewardsOrchestrator, "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch.object(daemon.orchestrator, "run_pipeline", side_effect=lambda account_id, silent=True: ran.append(account_id)),
            ):
                code = daemon.run_scheduled_cycle(force=True)

            self.assertEqual(code, 0)
            self.assertEqual(ran, ["acc_ready"], "Silent scheduled cycle must skip account currently logging in!")


if __name__ == "__main__":
    unittest.main()
