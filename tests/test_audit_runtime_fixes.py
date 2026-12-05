# -*- coding: utf-8 -*-
"""Regression tests for P0/P1/P2 runtime, scheduler, config, API, logger, and packaging audit fixes."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import app.config as cfg_mod
from app.models import DailySnapshot
from tests._helpers import isolated_config_env

ROOT_DIR = Path(__file__).resolve().parent.parent


class _FakeResp:
    def __init__(self, status_code: int = 200, json_data=None, text: str = ""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text else (json.dumps(json_data) if json_data is not None else "")

    def json(self):
        return self._json_data


class TestRuntimeAuditP0Fixes(unittest.TestCase):
    def test_clear_stop_resets_manual_stop_ts_so_next_cycle_runs_all_accounts(self):
        from app.engine import orchestrator as orch_mod
        from app.scheduler import daemon

        orch = orch_mod.RewardsOrchestrator()
        orch.request_stop()
        self.assertTrue(orch.was_manually_stopped())

        orch.clear_stop()
        self.assertFalse(orch.was_manually_stopped())

        # Verify multi-account cycle does not break after Account 1 due to an earlier Stop click
        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "a1", "name": "A1", "email": "a1@e.com", "profile_dir": "profiles/a1", "enabled": True},
                {"id": "a2", "name": "A2", "email": "a2@e.com", "profile_dir": "profiles/a2", "enabled": True},
            ]
            cfg["schedule"]["account_gap_min"] = 0
            cfg["schedule"]["account_gap_max"] = 0
            cfg_mod.save_config(cfg)

            # Simulate a previous day's Stop click on the shared orchestrator
            daemon.orchestrator.request_stop()
            daemon.orchestrator.clear_stop()

            ran: list[str] = []

            def fake_run(account_id, silent=True, force=False):
                ran.append(account_id)
                return {"account_id": account_id}

            with (
                mock.patch.object(daemon, "_quick_network_ok", return_value=True),
                mock.patch.object(type(daemon.orchestrator), "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch.object(daemon.orchestrator, "is_account_logging_in", return_value=False),
                mock.patch.object(daemon.orchestrator, "run_pipeline", side_effect=fake_run),
            ):
                code = daemon.run_scheduled_cycle(force=True)

            self.assertEqual(code, 0)
            self.assertEqual(ran, ["a1", "a2"])

    def test_force_abort_and_shutdown_use_skip_quit_and_reap_on_create_driver_failure(self):
        from app.engine import orchestrator as orch_mod

        orch = orch_mod.RewardsOrchestrator()
        calls: list[tuple] = []

        def fake_cleanup(driver, quit_timeout=2.5, skip_quit=False):
            calls.append((driver, skip_quit))

        drv = mock.MagicMock()
        with mock.patch.object(orch_mod, "cleanup_driver_process", side_effect=fake_cleanup):
            orch._force_abort_driver(drv)
            self.assertEqual(calls, [(drv, True)])

            calls.clear()
            orch._set_active_driver(drv)
            orch.shutdown(timeout=0.5)
            self.assertEqual(calls, [(drv, True)])

        # When create_driver fails midway (driver remains None), finally must still call release_profile_locks
        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_fail", "name": "Fail", "email": "f@e.com", "profile_dir": "profiles/acc_fail", "enabled": True}
            ]
            cfg["active_account_id"] = "acc_fail"
            cfg_mod.save_config(cfg)

            with (
                mock.patch.object(orch_mod, "create_driver", side_effect=RuntimeError("boot crash")),
                mock.patch.object(orch_mod, "release_profile_locks") as mock_release,
            ):
                res = orch.inspect_account(account_id="acc_fail")

            self.assertIsNone(res)
            mock_release.assert_called_once()

    def test_silent_run_yields_when_gui_mutex_active_unless_force(self):
        import main as main_mod

        with (
            mock.patch.object(sys, "argv", ["main.py", "--silent-run"]),
            mock.patch.object(main_mod, "_is_gui_already_running", return_value=True),
            mock.patch.object(main_mod, "run_scheduled_cycle") as mock_cycle,
            mock.patch.object(main_mod.logger, "close") as mock_close,
        ):
            with self.assertRaises(SystemExit) as ctx:
                main_mod.main()
            self.assertEqual(ctx.exception.code, 0)
            mock_cycle.assert_not_called()
            mock_close.assert_called()

        with (
            mock.patch.object(sys, "argv", ["main.py", "--silent-run", "--force"]),
            mock.patch.object(main_mod, "_is_gui_already_running", return_value=True),
            mock.patch.object(main_mod, "_assign_kill_on_close_job"),
            mock.patch.object(main_mod, "_shutdown_orchestrator"),
            mock.patch.object(main_mod, "run_scheduled_cycle", return_value=0) as mock_cycle,
            mock.patch.object(main_mod.logger, "close"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                main_mod.main()
            self.assertEqual(ctx.exception.code, 0)
            mock_cycle.assert_called_once_with(force=True)


class TestRuntimeAuditP1Fixes(unittest.TestCase):
    def test_inspect_account_does_not_overwrite_last_attempt_at_or_delay_scheduler(self):
        from app.engine import orchestrator as orch_mod
        from app.scheduler import daemon

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_insp", "name": "Insp", "email": "i@e.com", "profile_dir": "profiles/acc_insp", "enabled": True}
            ]
            cfg["active_account_id"] = "acc_insp"
            cfg["schedule"]["time"] = "00:00"
            cfg["schedule"]["random_jitter_min"] = 0
            cfg["schedule"]["retry_interval_min"] = 60
            cfg_mod.save_config(cfg)

            snap = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="acc_insp",
                total_points=100,
                all_completed=False,
                missing_tasks=["必应搜索 (0/60 分)"],
            )
            fake_drv = mock.MagicMock()
            fake_insp = mock.MagicMock()
            fake_insp.is_logged_in.return_value = True
            fake_insp.fetch_full_snapshot.return_value = snap

            orch = orch_mod.RewardsOrchestrator()
            with (
                mock.patch.object(orch_mod, "create_driver", return_value=fake_drv),
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_insp),
                mock.patch.object(orch_mod, "save_web_cookies_from_driver"),
                mock.patch.object(orch_mod, "cleanup_driver_process"),
                mock.patch.object(orch_mod, "release_profile_locks"),
            ):
                res = orch.inspect_account(account_id="acc_insp")

            self.assertIsNotNone(res)
            st = orch_mod.load_account_status("acc_insp")
            self.assertIsNone(st.get("last_attempt_at"))
            self.assertEqual(st.get("daily_attempts"), 0)
            self.assertTrue(
                daemon._should_run_account_now("acc_insp", cfg["schedule"], force=False),
                "Inspecting status must not delay the initial scheduled run!",
            )

    def test_yesterday_last_attempt_at_does_not_block_today_schedule(self):
        from app.scheduler import daemon

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["schedule"]["time"] = "00:00"
            cfg["schedule"]["random_jitter_min"] = 0
            cfg["schedule"]["retry_interval_min"] = 60
            cfg_mod.save_config(cfg)

            yesterday = (date.today() - timedelta(days=1)).isoformat()
            recent_ts = (datetime.now() - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
            cfg_mod.atomic_write_json(
                cfg_mod.get_status_file("acc_roll"),
                {
                    "date": yesterday,
                    "completed": False,
                    "daily_attempts": 2,
                    "last_attempt_at": recent_ts,
                },
            )
            self.assertTrue(daemon._should_run_account_now("acc_roll", cfg["schedule"], force=False))

    def test_force_bypasses_daily_cap_and_skipped_run_avoids_inter_account_gap(self):
        from app.engine import orchestrator as orch_mod
        from app.scheduler import daemon

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "cap1", "name": "C1", "email": "c1@e.com", "profile_dir": "profiles/cap1", "enabled": True},
                {"id": "cap2", "name": "C2", "email": "c2@e.com", "profile_dir": "profiles/cap2", "enabled": True},
            ]
            cfg["schedule"]["max_daily_attempts"] = 2
            cfg["schedule"]["account_gap_min"] = 10
            cfg["schedule"]["account_gap_max"] = 10
            cfg_mod.save_config(cfg)

            # Exhaust cap1 daily attempts
            incomplete = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d 08:00:00"),
                account_id="cap1",
                total_points=500,
                all_completed=False,
                missing_tasks=["必应搜索 (0/60 分)"],
            )
            orch_mod._save_account_status("cap1", incomplete, increment_attempt=True, max_daily_attempts=2)
            st2 = orch_mod._save_account_status("cap1", incomplete, increment_attempt=True, max_daily_attempts=2)
            self.assertTrue(st2["daily_limit_reached"])

            # With force=True, run_pipeline must NOT bail out on daily cap
            cfg["tasks"] = {
                "daily_set": False,
                "earn_tasks": False,
                "mobile_checkin": False,
                "edge_browse": False,
                "bing_search": False,
                "auto_claim": False,
            }
            cfg_mod.save_config(cfg)
            orch = orch_mod.RewardsOrchestrator()
            fake_drv = mock.MagicMock()
            fake_insp = mock.MagicMock()
            fake_insp.is_logged_in.return_value = True
            fake_insp.fetch_full_snapshot.return_value = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d 09:00:00"),
                account_id="cap1",
                total_points=500,
                all_completed=True,
                missing_tasks=[],
            )
            with (
                mock.patch.object(orch_mod, "create_driver", return_value=fake_drv) as m_create,
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_insp),
                mock.patch.object(orch_mod, "save_web_cookies_from_driver"),
                mock.patch.object(orch_mod, "cleanup_driver_process"),
                mock.patch.object(orch_mod, "release_profile_locks"),
            ):
                res = orch.run_pipeline(account_id="cap1", modules=None, silent=True, force=True)
            self.assertIsNotNone(res)
            m_create.assert_called_once()

            # Skipped first account must NOT trigger 10-minute inter-account gap before second account
            ran_order: list[str] = []

            def fake_run(account_id, silent=True, force=False):
                ran_order.append(account_id)
                if account_id == "cap1":
                    daemon.orchestrator._last_run_skipped = True
                    return None
                daemon.orchestrator._last_run_skipped = False
                return {"account_id": account_id}

            with (
                mock.patch.object(daemon, "_quick_network_ok", return_value=True),
                mock.patch.object(type(daemon.orchestrator), "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch.object(daemon.orchestrator, "is_account_logging_in", return_value=False),
                mock.patch.object(daemon.orchestrator, "run_pipeline", side_effect=fake_run),
                mock.patch.object(daemon, "_sleep_interruptible", side_effect=AssertionError("Must not sleep after skipped account")),
            ):
                code = daemon.run_scheduled_cycle(force=True)
            self.assertEqual(code, 0)
            self.assertEqual(ran_order, ["cap1", "cap2"])

    def test_standalone_mobile_only_config_increments_attempts_and_daily_limit_uses_max(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "mob_only", "name": "Mob", "email": "m@e.com", "profile_dir": "profiles/mob_only", "enabled": True}
            ]
            cfg["active_account_id"] = "mob_only"
            cfg["tasks"] = {
                "daily_set": False,
                "earn_tasks": False,
                "mobile_checkin": True,
                "edge_browse": False,
                "bing_search": False,
                "auto_claim": False,
            }
            cfg["schedule"]["max_daily_attempts"] = 3
            cfg_mod.save_config(cfg)

            incomplete_snap = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d 09:00:00"),
                account_id="mob_only",
                total_points=500,
                all_completed=False,
                missing_tasks=["移动应用签到 (0/1)"],
            )
            orch = orch_mod.RewardsOrchestrator()
            with (
                mock.patch.object(orch_mod, "fetch_web_rewards_info", return_value=None),
                mock.patch.object(orch_mod, "run_mobile_checkin", return_value={"available": True, "completed": False, "error": "dapi_me_failed"}),
                mock.patch("app.engine.rewards_api.ApiRewardsInspector.fetch_full_snapshot", return_value=incomplete_snap),
            ):
                orch.run_pipeline(account_id="mob_only", modules=None, silent=True)
                st1 = orch_mod.load_account_status("mob_only")
                self.assertEqual(st1["daily_attempts"], 1)
                self.assertFalse(st1["daily_limit_reached"])

                orch.run_pipeline(account_id="mob_only", modules=None, silent=True)
                st2 = orch_mod.load_account_status("mob_only")
                self.assertEqual(st2["daily_attempts"], 2)
                self.assertFalse(st2["daily_limit_reached"], "max_daily_attempts=3 must not mark limit reached at 2")

                orch.run_pipeline(account_id="mob_only", modules=None, silent=True)
                st3 = orch_mod.load_account_status("mob_only")
                self.assertEqual(st3["daily_attempts"], 3)
                self.assertTrue(st3["daily_limit_reached"])

    def test_midnight_rollover_drops_stale_date_flags(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            yesterday = (date.today() - timedelta(days=1)).isoformat()
            st = orch_mod._save_account_status(
                "acc_mid",
                None,
                extra_flags={
                    "mobile_attempted_date": yesterday,
                    "punchcards_checked_date": yesterday,
                    "mobile_geo_blocked": False,
                },
            )
            self.assertNotIn("mobile_attempted_date", st)
            self.assertNotIn("punchcards_checked_date", st)
            self.assertEqual(st.get("mobile_geo_blocked"), False)

    def test_mutate_config_raises_on_corrupt_json_without_wiping_disk(self):
        with isolated_config_env():
            corrupt = "{broken json"
            cfg_mod.CONFIG_FILE.write_text(corrupt, encoding="utf-8")

            with self.assertRaises(RuntimeError):
                cfg_mod.update_config({"ui": {"theme": "dark"}})

            self.assertEqual(cfg_mod.CONFIG_FILE.read_text(encoding="utf-8"), corrupt)

    def test_mobile_checkin_network_error_not_geo_blocked_and_read_401_refresh(self):
        from app.engine import mobile_checkin, rewards_api

        with isolated_config_env():
            acc = {"id": "acc_net", "name": "Net", "email": "n@e.com", "profile_dir": "profiles/acc_net"}
            oauth_file = cfg_mod.get_mobile_oauth_file(acc["id"], cfg_mod.resolve_profile_dir(acc))
            rewards_api.write_encrypted_json(
                oauth_file,
                {"access_token": "tok1", "refresh_token": "ref1", "expires_at": int(time.time()) + 3600},
            )

            me_payload = {
                "response": {
                    "country": "us",
                    "balance": 1000,
                    "profile": {"attributes": {"country": "us"}},
                    "promotions": [
                        {
                            "name": "gamification_sapphire_dailycheckin",
                            "attributes": {
                                "type": "checkin",
                                "offerid": "gamification_sapphire_dailycheckin",
                                "progress": "0",
                                "complete": "False",
                            },
                        },
                        {
                            "name": "ENUS_readarticle3_30points",
                            "attributes": {
                                "type": "readtoearn",
                                "offerid": "ENUS_readarticle3_30points",
                                "progress": "0",
                                "max": "30",
                                "complete": "False",
                            },
                        },
                    ],
                }
            }

            class FailingSession:
                def get(self, url, **kwargs):
                    return _FakeResp(200, me_payload)

                def post(self, url, json=None, **kwargs):
                    # Both checkin and read-to-earn fail with HTTP 500
                    return _FakeResp(500, {"error": "server_error"})

                def close(self):
                    pass

            with mock.patch.object(mobile_checkin, "create_http_session", return_value=FailingSession()):
                res = mobile_checkin.run_mobile_checkin(
                    driver=None, account=acc, read_delay_min=0.0, read_delay_max=0.0
                )

            self.assertFalse(res.get("geo_blocked"), "Transient 500 must NOT set geo_blocked=True")
            self.assertEqual(res.get("error"), "dapi_checkin_failed")
            self.assertFalse(res.get("read_to_earn_checked"), "HTTP 500 must NOT mark read-to-earn checked")

            # Verify discovered country ('us') was persisted to mobile_device.json
            dev = mobile_checkin.get_or_create_mobile_device_profile(acc)
            self.assertEqual(dev.get("country"), "us")

    def test_mobile_read_to_earn_401_refresh_and_skipped_false_when_posted(self):
        from app.engine import mobile_checkin, rewards_api

        with isolated_config_env():
            acc = {"id": "acc_r401", "name": "R401", "email": "r@e.com", "profile_dir": "profiles/acc_r401"}
            oauth_file = cfg_mod.get_mobile_oauth_file(acc["id"], cfg_mod.resolve_profile_dir(acc))
            rewards_api.write_encrypted_json(
                oauth_file,
                {"access_token": "old_tok", "refresh_token": "ref_tok", "expires_at": int(time.time()) + 3600},
            )

            me_payload = {
                "response": {
                    "country": "cn",
                    "balance": 1000,
                    "profile": {"attributes": {"country": "cn"}},
                    "promotions": [
                        {
                            "name": "gamification_sapphire_dailycheckin",
                            "attributes": {
                                "type": "checkin",
                                "offerid": "gamification_sapphire_dailycheckin",
                                "progress": "1",
                                "complete": "True",
                            },
                        },
                        {
                            "name": "ENUS_readarticle3_30points",
                            "attributes": {
                                "type": "readtoearn",
                                "offerid": "ENUS_readarticle3_30points",
                                "progress": "27",
                                "max": "30",
                                "complete": "False",
                            },
                        },
                    ],
                }
            }

            art_attempts = {"n": 0}

            class RefreshSession:
                def get(self, url, **kwargs):
                    return _FakeResp(200, me_payload)

                def post(self, url, data=None, json=None, headers=None, **kwargs):
                    if "oauth20_token.srf" in url:
                        return _FakeResp(200, {"access_token": "new_tok", "expires_in": 3600})
                    art_attempts["n"] += 1
                    if art_attempts["n"] == 1:
                        return _FakeResp(401, {"error": "expired"})
                    return _FakeResp(200, {"response": {"activity": {"p": 3}}})

                def close(self):
                    pass

            with mock.patch.object(mobile_checkin, "create_http_session", return_value=RefreshSession()):
                res = mobile_checkin.run_mobile_checkin(
                    driver=None, account=acc, read_delay_min=0.0, read_delay_max=0.0
                )

            self.assertEqual(art_attempts["n"], 2, "401 during read-to-earn must refresh token and retry")
            self.assertTrue(res.get("read_to_earn_checked"))
            self.assertFalse(res.get("skipped"), "When Read-to-Earn posted articles, skipped must be False")

    def test_safe_rotating_handler_survives_windows_permission_error(self):
        from app.logger import AppLogger

        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "rewards.log"
            al = AppLogger(max_bytes=50, backup_count=2)
            al.set_log_file(log_path)
            try:
                al.info("first line long enough to exceed 50 bytes easily " + "x" * 40)
                with mock.patch("logging.handlers.RotatingFileHandler.doRollover", side_effect=PermissionError("locked")):
                    al.info("second line must still be written despite rollover lock")
                al.close()
                content = log_path.read_text(encoding="utf-8")
                self.assertIn("second line must still be written", content)
            finally:
                al.close()


class TestRuntimeAuditP2Fixes(unittest.TestCase):
    def test_bootstrap_accounts_resolves_relative_profile_dir_against_app_dir(self):
        with isolated_config_env() as root:
            legacy_dir = root / "edge_profile"
            legacy_dir.mkdir(parents=True, exist_ok=True)
            (legacy_dir / "Local State").write_text("{}", encoding="utf-8")

            cfg = {
                "accounts": [
                    {
                        "id": "existing_legacy",
                        "name": "Existing",
                        "email": "e@e.com",
                        "profile_dir": "edge_profile",
                        "enabled": True,
                    }
                ],
                "legacy_migrated": False,
            }
            orig_cwd = os.getcwd()
            with tempfile.TemporaryDirectory() as other_cwd:
                try:
                    os.chdir(other_cwd)
                    out = cfg_mod._bootstrap_accounts(cfg)
                finally:
                    os.chdir(orig_cwd)

            ids = [a["id"] for a in out["accounts"]]
            self.assertEqual(ids, ["existing_legacy"], "Must not duplicate legacy_main when CWD != APP_DIR")

    def test_rewards_api_explicit_zero_claimable_points_not_overridden_by_prev(self):
        from app.engine import rewards_api

        today_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        prev = DailySnapshot(timestamp=today_ts, account_id="a1", claimable_points=50)
        web_data = {
            "dashboard": {
                "claimablePoints": 0,
                "userStatus": {
                    "availablePoints": 2000,
                    "counters": {"pcSearch": [{"pointProgress": 60, "pointProgressMax": 60}]},
                },
            }
        }
        snap = rewards_api.parse_getuserinfo_to_snapshot(web_data, account={"id": "a1"}, prev_snapshot=prev)
        self.assertEqual(snap.claimable_points, 0)

    def test_win_task_4h_limit_retry_bound_and_build_exe_hygiene(self):
        from app.scheduler import win_task

        self.assertEqual(win_task._get_retry_interval_min({"retry_interval_min": 10}), 10)
        wt_src = (ROOT_DIR / "app" / "scheduler" / "win_task.py").read_text(encoding="utf-8")
        self.assertIn("-Hours 4", wt_src)

        build_src = (ROOT_DIR / "build_exe.py").read_text(encoding="utf-8")
        self.assertNotIn('"cryptography"', build_src)
        self.assertIn("selenium-manager.exe", build_src)
        self.assertIn("[WARNING] curl_cffi", build_src)


if __name__ == "__main__":
    unittest.main()
