# -*- coding: utf-8 -*-
"""Offline/mocked tests for daemon.py, win_task.py, bridge.py, tray.py, and orchestrator.py."""

from __future__ import annotations

import json
import os
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import psutil

import app.config as cfg_mod
from app.models import DailySnapshot
from tests._helpers import isolated_config_env


class TestDaemonSchedulingAndStealth(unittest.TestCase):
    def test_daily_jitter_is_stable_per_day_and_within_bounds(self):
        from datetime import date
        from app.scheduler import daemon

        with isolated_config_env():
            sched = {"time": "08:30", "random_jitter_min": 30}
            d1 = date(2026, 12, 4)
            j1 = daemon.get_daily_jitter_minutes(sched, today=d1)
            j2 = daemon.get_daily_jitter_minutes(sched, today=d1)
            self.assertEqual(j1, j2, "Daily jitter must be stable on the same date")
            self.assertGreaterEqual(j1, 0)
            self.assertLessEqual(j1, 30)

            eff_h, eff_m = daemon.get_effective_start_time(sched, today=d1)
            self.assertEqual(eff_h * 60 + eff_m, 8 * 60 + 30 + j1)

    def test_inter_account_gap_honors_stop_event_and_respects_enabled(self):
        from app.scheduler import daemon

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc1", "name": "A1", "email": "a1@e.com", "profile_dir": "profiles/acc1", "enabled": True},
                {"id": "acc2", "name": "A2", "email": "a2@e.com", "profile_dir": "profiles/acc2", "enabled": True},
            ]
            cfg["schedule"]["enabled"] = False
            cfg["schedule"]["account_gap_min"] = 10
            cfg["schedule"]["account_gap_max"] = 10
            cfg_mod.save_config(cfg)

            # Disabled schedule skips when force=False
            with mock.patch.object(daemon.orchestrator, "run_pipeline") as mock_run:
                code = daemon.run_scheduled_cycle(force=False)
            self.assertEqual(code, 0)
            mock_run.assert_not_called()

            # Now test force=True with 2 accounts: stop_event set after first account cancels 10-min gap immediately
            stop_ev = threading.Event()
            ran_ids: list[str] = []

            def fake_run(account_id, silent=True):
                ran_ids.append(account_id)
                # Trigger stop during the inter-account gap
                threading.Timer(0.15, stop_ev.set).start()

            with (
                mock.patch.object(daemon, "_quick_network_ok", return_value=True),
                mock.patch.object(type(daemon.orchestrator), "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch.object(daemon.orchestrator, "is_account_logging_in", return_value=False),
                mock.patch.object(daemon.orchestrator, "run_pipeline", side_effect=fake_run),
            ):
                t0 = time.monotonic()
                code = daemon.run_scheduled_cycle(force=True, stop_event=stop_ev)
                elapsed = time.monotonic() - t0

            self.assertEqual(code, 0)
            self.assertEqual(ran_ids, ["acc1"], "Second account should be cancelled when stop_event fires during gap")
            self.assertLess(elapsed, 3.0, "Inter-account gap did not wake promptly on stop_event")

    def test_offline_returns_code_1_and_backoff_constant(self):
        from app.scheduler import daemon

        self.assertGreaterEqual(daemon.OFFLINE_BACKOFF_SECONDS, 300)
        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc1", "name": "A1", "email": "a1@e.com", "profile_dir": "profiles/acc1", "enabled": True},
            ]
            cfg_mod.save_config(cfg)

            with (
                mock.patch("socket.create_connection", side_effect=OSError("offline")),
                mock.patch.object(daemon.orchestrator, "is_account_logging_in", return_value=False),
            ):
                code = daemon.run_scheduled_cycle(force=True)
            self.assertEqual(code, 1)


class TestWinTaskSafety(unittest.TestCase):
    def test_clean_browser_caches_preserves_edge_wallet_and_shopping(self):
        from app.scheduler import win_task

        with isolated_config_env() as root:
            prof = root / "profiles" / "acc1"
            default_dir = prof / "Default"
            wallet_dir = default_dir / "Edge Wallet"
            shopping_dir = default_dir / "Edge Shopping"
            cache_dir = default_dir / "Cache"
            wallet_dir.mkdir(parents=True)
            shopping_dir.mkdir(parents=True)
            cache_dir.mkdir(parents=True)
            (wallet_dir / "wallet.dat").write_text("keep", encoding="utf-8")
            (shopping_dir / "shop.dat").write_text("keep", encoding="utf-8")
            (cache_dir / "blob.tmp").write_bytes(b"x" * 1024)

            cfg = {
                "accounts": [
                    {
                        "id": "acc1",
                        "name": "Acc1",
                        "email": "a@example.com",
                        "profile_dir": "profiles/acc1",
                        "enabled": True,
                    }
                ],
                "active_account_id": "acc1",
            }
            cfg_mod.save_config(cfg)

            from app.engine.orchestrator import RewardsOrchestrator
            with (
                mock.patch.object(RewardsOrchestrator, "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch("app.engine.browser.kill_profile_browsers", return_value=0, create=True),
            ):
                win_task.clean_browser_caches()

            self.assertTrue((wallet_dir / "wallet.dat").exists(), "Edge Wallet MUST NOT be deleted!")
            self.assertTrue((shopping_dir / "shop.dat").exists(), "Edge Shopping MUST NOT be deleted!")

    def test_clean_browser_caches_skips_active_login_sentinel(self):
        from app.scheduler import win_task

        with isolated_config_env() as root:
            prof = root / "profiles" / "acc_login"
            cache_dir = prof / "Default" / "Cache"
            cache_dir.mkdir(parents=True)
            cache_file = cache_dir / "keep_while_logging_in.tmp"
            cache_file.write_bytes(b"x" * 1024)

            me = psutil.Process(os.getpid())
            sentinel = prof / ".login_session.json"
            sentinel.write_text(
                json.dumps({"pid": me.pid, "create_time": me.create_time()}),
                encoding="utf-8",
            )

            cfg = {
                "accounts": [
                    {
                        "id": "acc_login",
                        "name": "Login",
                        "email": "l@example.com",
                        "profile_dir": "profiles/acc_login",
                        "enabled": True,
                    }
                ],
                "active_account_id": "acc_login",
            }
            cfg_mod.save_config(cfg)

            from app.engine.orchestrator import RewardsOrchestrator
            with mock.patch.object(RewardsOrchestrator, "is_running", new_callable=mock.PropertyMock, return_value=False):
                win_task.clean_browser_caches()

            self.assertTrue(
                cache_file.exists(),
                "clean_browser_caches must NOT touch profile while .login_session.json sentinel is active!",
            )

    def test_uninstall_windows_task_checks_returncode(self):
        from app.scheduler import win_task

        fake_fail = mock.MagicMock(returncode=1, stdout="", stderr="Access denied")
        with mock.patch("subprocess.run", return_value=fake_fail):
            res = win_task.uninstall_windows_task()
        ok = res[0] if isinstance(res, tuple) else bool(res)
        self.assertFalse(ok, "uninstall_windows_task must return False on non-zero returncode")


class TestBridgeCleanup(unittest.TestCase):
    def test_delete_account_removes_orphaned_files(self):
        from app.ui.bridge import DesktopBridge

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "keep_acc", "name": "Keep", "email": "k@e.com", "profile_dir": "profiles/keep_acc", "enabled": True},
                {"id": "del_acc", "name": "Del", "email": "d@e.com", "profile_dir": "profiles/del_acc", "enabled": True},
            ]
            cfg["active_account_id"] = "keep_acc"
            cfg_mod.save_config(cfg)

            st_file = cfg_mod.get_status_file("del_acc")
            sn_file = cfg_mod.get_snapshot_file("del_acc")
            kw_file = cfg_mod.get_used_keywords_file("del_acc")
            for f in (st_file, sn_file, kw_file):
                f.write_text("{}", encoding="utf-8")

            bridge = DesktopBridge()
            res = bridge.delete_account("del_acc")
            self.assertTrue(res.get("ok"), f"delete_account failed: {res}")
            self.assertFalse(st_file.exists(), "status_<id>.json was not cleaned up")
            self.assertFalse(sn_file.exists(), "snapshot_<id>.json was not cleaned up")
            self.assertFalse(kw_file.exists(), "used_keywords_<id>.json was not cleaned up")


class TestOrchestratorCoreInvariants(unittest.TestCase):
    def test_inspect_always_headless_and_releases_resources(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_api", "name": "API", "email": "a@e.com", "profile_dir": "profiles/acc_api", "enabled": True}
            ]
            cfg["active_account_id"] = "acc_api"
            cfg["browser"]["edge_browse_mode"] = "background_window"
            cfg["browser"]["headless_for_tasks"] = False
            cfg_mod.save_config(cfg)

            fake_snap = DailySnapshot(
                timestamp="2026-12-04 12:00:00",
                account_id="acc_api",
                total_points=8888,
                streak_days=10,
            )
            fake_drv = mock.MagicMock()
            fake_insp = mock.MagicMock()
            fake_insp.is_logged_in.return_value = True
            fake_insp.fetch_full_snapshot.return_value = fake_snap

            orch = orch_mod.RewardsOrchestrator()
            with (
                mock.patch.object(orch_mod, "create_driver", return_value=fake_drv) as mock_create,
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_insp),
                mock.patch.object(orch_mod, "save_web_cookies_from_driver"),
                mock.patch.object(orch_mod, "cleanup_driver_process") as mock_clean,
                mock.patch.object(orch_mod, "release_profile_locks") as mock_release,
            ):
                snap = orch.inspect_account(account_id="acc_api")

            self.assertIsNotNone(snap)
            self.assertEqual(snap["total_points"], 8888)
            self.assertEqual(mock_create.call_args.kwargs.get("mode"), "headless")
            mock_clean.assert_called_once_with(fake_drv)
            mock_release.assert_called_once()

    def test_browser_free_standalone_mobile_checkin_no_browser(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_mob", "name": "Mob", "email": "m@e.com", "profile_dir": "profiles/acc_mob", "enabled": True}
            ]
            cfg["active_account_id"] = "acc_mob"
            cfg_mod.save_config(cfg)

            fake_snap = DailySnapshot(
                timestamp="2026-12-04 12:00:00",
                account_id="acc_mob",
                total_points=5020,
                streak_days=3,
            )
            orch = orch_mod.RewardsOrchestrator()
            with (
                mock.patch.object(orch_mod, "fetch_web_rewards_info", return_value={"dashboard": {"userStatus": {"availablePoints": 5000}}}),
                mock.patch.object(
                    orch_mod,
                    "run_mobile_checkin",
                    return_value={"available": True, "completed": True, "read_to_earn_checked": True},
                ) as mock_mob,
                mock.patch("app.engine.rewards_api.ApiRewardsInspector.fetch_full_snapshot", return_value=fake_snap),
                mock.patch.object(orch_mod, "create_driver", side_effect=AssertionError("Standalone mobile_checkin must NOT launch Edge!")),
            ):
                res = orch.run_pipeline(account_id="acc_mob", modules=["mobile_checkin"])

            self.assertIsNotNone(res)
            mock_mob.assert_called_once()
            self.assertIsNone(mock_mob.call_args.kwargs.get("driver"))
            st = orch_mod.load_account_status("acc_mob")
            self.assertEqual(st.get("gained"), 20)

    def test_headless_logged_out_fails_fast_without_240s_hang(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_out", "name": "Out", "email": "o@e.com", "profile_dir": "profiles/acc_out", "enabled": True}
            ]
            cfg["active_account_id"] = "acc_out"
            cfg["browser"]["edge_browse_mode"] = "headless"
            cfg["browser"]["headless_for_tasks"] = True
            cfg_mod.save_config(cfg)

            fake_driver = mock.MagicMock()
            fake_insp = mock.MagicMock()
            fake_insp.is_logged_in.return_value = False
            fake_insp.wait_for_interactive_login.side_effect = AssertionError("Must NOT wait 240s when headless/silent!")

            orch = orch_mod.RewardsOrchestrator()
            with (
                mock.patch.object(orch_mod, "create_driver", return_value=fake_driver),
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_insp),
                mock.patch.object(orch_mod, "cleanup_driver_process") as mock_clean,
                mock.patch.object(orch_mod, "release_profile_locks"),
            ):
                t0 = time.monotonic()
                res = orch.run_pipeline(account_id="acc_out", modules=["bing_search"], silent=True)
                elapsed = time.monotonic() - t0

            self.assertIsNone(res)
            self.assertLess(elapsed, 3.0)
            mock_clean.assert_called_once_with(fake_driver)

    def test_status_persistence_preserves_same_day_and_accumulates_gained(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            snap1 = DailySnapshot(
                timestamp="2026-12-04 09:00:00",
                account_id="acc_st",
                total_points=1000,
                streak_days=7,
                all_completed=True,
                missing_tasks=[],
            )
            orch_mod._save_account_status("acc_st", snap1, gained=50)
            # Subsequent run gains +30 -> total gained should be 80
            snap2 = DailySnapshot(
                timestamp="2026-12-04 10:00:00",
                account_id="acc_st",
                total_points=1030,
                streak_days=7,
                all_completed=True,
                missing_tasks=[],
            )
            orch_mod._save_account_status("acc_st", snap2, gained=30)
            st2 = orch_mod.load_account_status("acc_st")
            self.assertEqual(st2["gained"], 80)
            self.assertEqual(st2["points"], 1030)

            # Inspect or error (snapshot=None, gained=None) must preserve same-day points/streak/completed/gained
            orch_mod._save_account_status("acc_st", None, gained=None, error="transient_err")
            st3 = orch_mod.load_account_status("acc_st")
            self.assertEqual(st3["points"], 1030)
            self.assertEqual(st3["streak"], 7)
            self.assertTrue(st3["completed"])
            self.assertEqual(st3["gained"], 80)
            self.assertEqual(st3["last_error"], "transient_err")

    def test_single_consistent_browser_mode_and_graceful_shutdown(self):
        from app.engine import orchestrator as orch_mod

        # When edge_browse is in run_set, even if headless_for_tasks=True, pick single consistent background_window (no flip!)
        mode = orch_mod._resolve_pipeline_browser_mode(
            {"headless_for_tasks": True, "edge_browse_mode": "background_window"},
            silent=True,
            run_set={"bing_search", "edge_browse"},
        )
        self.assertEqual(mode, "background_window")

        # Test graceful shutdown clears active driver and sets stop event
        orch = orch_mod.RewardsOrchestrator()
        fake_drv = mock.MagicMock()
        orch._set_active_driver(fake_drv)
        with mock.patch.object(orch_mod, "cleanup_driver_process") as mock_clean:
            ok = orch.shutdown(timeout=1.0)
        self.assertTrue(ok)
        mock_clean.assert_called_once_with(fake_drv)

    def test_profile_lock_does_not_unlink_lockfile_and_login_sentinel(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env() as root:
            prof = root / "profiles" / "lock_test"
            prof.mkdir(parents=True)

            lock = orch_mod.ProfileLock(prof)
            acquired = lock.acquire()
            self.assertTrue(acquired)
            self.assertTrue(lock.lock_file.exists())
            # Second lock on same profile must fail while held
            lock2 = orch_mod.ProfileLock(prof)
            self.assertFalse(lock2.acquire())

            lock.release()
            self.assertTrue(
                lock.lock_file.exists(),
                "ProfileLock.release() must NOT unlink the lockfile (causes cross-process race)",
            )
            # Can re-acquire cleanly after release
            self.assertTrue(lock2.acquire())
            lock2.release()

            # Test is_profile_logging_in with current live process vs stale/dead PID
            me = psutil.Process(os.getpid())
            sentinel = prof / ".login_session.json"
            sentinel.write_text(
                json.dumps({"pid": me.pid, "create_time": me.create_time()}),
                encoding="utf-8",
            )
            self.assertTrue(orch_mod.is_profile_logging_in(prof))

            sentinel.write_text(
                json.dumps({"pid": 99999999, "create_time": 1.0}),
                encoding="utf-8",
            )
            self.assertFalse(orch_mod.is_profile_logging_in(prof))


if __name__ == "__main__":
    unittest.main()
