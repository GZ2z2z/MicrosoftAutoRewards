# -*- coding: utf-8 -*-
"""
Unit tests for v2.2.3 Edge 30-min browsing diagnosis, headless reactivation fix,
login guidance, and version bump:
1. is_edge_profile_signed_in() detection on Preferences + Local State (True / False / None).
2. run_edge_30min_browsing() emits clear actionable [WARN] when Edge Profile is not signed in,
   without hard-blocking execution.
3. Headless mode (stall_limit == 2) actually executes reactivation telemetry beacons on the
   1st stall (stall_count == 1 < stall_limit == 2) instead of dead-code skipping.
4. orchestrator.py login_account() explicitly guides Edge Profile sign-in at edge://settings/profiles
   and run_pipeline() passes profile_dir to run_edge_30min_browsing().
5. APP_VERSION == "2.2.3" and index.html shows Desktop Automation · v2.2.3.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import psutil

import app.config as cfg_mod

ROOT_DIR = Path(__file__).resolve().parent.parent


class TestEdgeProfileSignInDetection(unittest.TestCase):
    def test_signed_in_via_preferences_account_info(self):
        from app.engine.edge_browse import is_edge_profile_signed_in

        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "acc1"
            (prof / "Default").mkdir(parents=True)
            (prof / "Default" / "Preferences").write_text(
                json.dumps({"account_info": [{"email": "user@example.com", "account_id": "msa_1"}]}),
                encoding="utf-8",
            )
            self.assertIs(is_edge_profile_signed_in(prof), True)

    def test_signed_in_via_local_state_consented_or_user_name(self):
        from app.engine.edge_browse import is_edge_profile_signed_in

        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "acc2"
            prof.mkdir(parents=True)
            (prof / "Local State").write_text(
                json.dumps(
                    {
                        "profile": {
                            "info_cache": {
                                "Default": {
                                    "is_consented_primary_account": True,
                                    "user_name": "",
                                    "gaia_id": "",
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            self.assertIs(is_edge_profile_signed_in(prof), True)

            # Also verify user_name / gaia_id alone
            (prof / "Local State").write_text(
                json.dumps(
                    {
                        "profile": {
                            "info_cache": {
                                "Default": {
                                    "is_consented_primary_account": False,
                                    "user_name": "user@outlook.com",
                                    "gaia_id": "",
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            self.assertIs(is_edge_profile_signed_in(prof), True)

    def test_web_only_login_empty_account_info_returns_false(self):
        from app.engine.edge_browse import is_edge_profile_signed_in

        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "web_only"
            (prof / "Default").mkdir(parents=True)
            (prof / "Default" / "Preferences").write_text(
                json.dumps({"account_info": []}),
                encoding="utf-8",
            )
            (prof / "Local State").write_text(
                json.dumps(
                    {
                        "profile": {
                            "info_cache": {
                                "Default": {
                                    "is_consented_primary_account": False,
                                    "user_name": "",
                                    "gaia_id": "",
                                }
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            self.assertIs(is_edge_profile_signed_in(prof), False)

            # Even with only Preferences having empty account_info
            (prof / "Local State").unlink()
            self.assertIs(is_edge_profile_signed_in(prof), False)

    def test_missing_or_corrupt_files_return_none(self):
        from app.engine.edge_browse import is_edge_profile_signed_in

        self.assertIsNone(is_edge_profile_signed_in(None))
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does_not_exist"
            self.assertIsNone(is_edge_profile_signed_in(missing))

            empty_dir = Path(tmp) / "empty"
            empty_dir.mkdir()
            self.assertIsNone(is_edge_profile_signed_in(empty_dir))

            corrupt_dir = Path(tmp) / "corrupt"
            (corrupt_dir / "Default").mkdir(parents=True)
            (corrupt_dir / "Default" / "Preferences").write_text("{broken json", encoding="utf-8")
            (corrupt_dir / "Local State").write_text("not-json", encoding="utf-8")
            self.assertIsNone(is_edge_profile_signed_in(corrupt_dir))

    def test_profile_1_without_default_returns_true_and_unsigned_returns_false(self):
        from app.engine.edge_browse import is_edge_profile_signed_in

        with tempfile.TemporaryDirectory() as tmp:
            # Case A: Active profile is "Profile 1" with NO "Default" directory at all
            prof = Path(tmp) / "small_acc"
            (prof / "Profile 1").mkdir(parents=True)
            (prof / "Local State").write_text(
                json.dumps(
                    {
                        "profile": {
                            "last_used": "Profile 1",
                            "info_cache": {
                                "Profile 1": {
                                    "user_name": "small@gmail.com",
                                    "gaia_id": "g_123",
                                    "is_consented_primary_account": True,
                                }
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            (prof / "Profile 1" / "Preferences").write_text(
                json.dumps({"account_info": [{"email": "small@gmail.com"}]}),
                encoding="utf-8",
            )
            self.assertIs(is_edge_profile_signed_in(prof), True)

            # Case B: Only Profile 1/Preferences exists (no Local State, no Default)
            (prof / "Local State").unlink()
            self.assertIs(is_edge_profile_signed_in(prof), True)

            # Case C: Profile 1 exists but account_info is empty and Local State is unsigned
            (prof / "Profile 1" / "Preferences").write_text(
                json.dumps({"account_info": []}),
                encoding="utf-8",
            )
            (prof / "Local State").write_text(
                json.dumps(
                    {
                        "profile": {
                            "last_used": "Profile 1",
                            "info_cache": {
                                "Profile 1": {
                                    "user_name": "",
                                    "gaia_id": "",
                                    "is_consented_primary_account": False,
                                }
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            self.assertIs(is_edge_profile_signed_in(prof), False)


class TestHeadlessReactivationAndProfileWarning(unittest.TestCase):
    def test_headless_first_stall_triggers_reactivation_beacons_and_warns_unsigned_profile(self):
        from app.engine import edge_browse

        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / "unsigned_prof"
            (prof / "Default").mkdir(parents=True)
            (prof / "Default" / "Preferences").write_text(json.dumps({"account_info": []}), encoding="utf-8")

            fake_driver = mock.MagicMock()
            fake_driver._mar_mode = "headless"
            fake_driver.current_window_handle = "b_tab"
            fake_driver.window_handles = ["b_tab", "c_tab"]
            fake_driver.current_url = "https://www.msn.cn/zh-cn"
            fake_inspector = mock.MagicMock()

            visited_urls: list[str] = []
            fake_driver.get.side_effect = lambda url: visited_urls.append(url)

            # Advance clock 6 min per time.time() call so every loop iteration hits _check_edge_progress
            fake_now = {"t": 1000.0}

            def advance_time():
                fake_now["t"] += 370.0
                return fake_now["t"]

            check_calls = {"n": 0}

            def stalled_check(*a, **kw):
                check_calls["n"] += 1
                return {"current": 0, "target": 30}

            with (
                mock.patch.object(edge_browse, "human_sleep", return_value=False),
                mock.patch.object(edge_browse, "interruptible_sleep", return_value=False),
                mock.patch.object(edge_browse, "simulate_scroll"),
                mock.patch.object(edge_browse, "wait_for_document_ready", return_value=True),
                mock.patch.object(edge_browse, "_check_edge_progress", side_effect=stalled_check),
                mock.patch.object(edge_browse.time, "time", side_effect=advance_time),
                mock.patch.object(edge_browse.logger, "warn") as m_warn,
            ):
                res = edge_browse.run_edge_30min_browsing(
                    fake_driver,
                    fake_inspector,
                    initial_tile={"current": 0, "target": 30},
                    profile_dir=prof,
                )

            self.assertFalse(res["completed"])
            self.assertTrue(res.get("stalled"))
            self.assertEqual(check_calls["n"], 2, "Headless mode still stops at stall_limit=2")

            # Initial activation (1) + 1st-stall reactivation (1) = 2 visits each!
            self.assertEqual(
                visited_urls.count(edge_browse.EDGE_STREAK_LAUNCH_URL),
                2,
                f"Headless 1st stall must reactivate EDGE_STREAK_LAUNCH_URL (visited={visited_urls})",
            )
            self.assertEqual(
                visited_urls.count(edge_browse.BING_STREAK_ACTIVATE_URL),
                2,
                f"Headless 1st stall must reactivate BING_STREAK_ACTIVATE_URL (visited={visited_urls})",
            )

            warn_msgs = [str(c.args[0]) for c in m_warn.call_args_list if c.args]
            profile_warns = [m for m in warn_msgs if "edge://settings/profiles" in m and "Profile 尚未登录" in m]
            self.assertGreaterEqual(
                len(profile_warns),
                2,
                f"Expected clear Profile sign-in warning before run and on stall abort; got {warn_msgs}",
            )


class TestOrchestratorLoginGuidanceAndVersionV224(unittest.TestCase):
    def test_orchestrator_login_guidance_and_profile_dir_passthrough(self):
        src = (ROOT_DIR / "app" / "engine" / "orchestrator.py").read_text(encoding="utf-8")
        self.assertIn("edge://settings/profiles", src)
        self.assertIn("Edge 30 分钟浏览打卡强依赖此浏览器级 Profile 绑定", src)
        self.assertIn("profile_dir=prof_dir", src)

    def test_app_version_is_2_2_4(self):
        self.assertEqual(cfg_mod.APP_VERSION, "2.2.4")
        html = (ROOT_DIR / "app" / "ui" / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("Desktop Automation · v2.2.4", html)


class TestProcessCleanupHardeningV224(unittest.TestCase):
    def test_release_profile_locks_deletes_devtools_port_waits_after_kill_and_warns_once_on_access_denied(self):
        from app.engine import browser

        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "acc_lock"
            prof.mkdir()
            (prof / "lockfile").write_text("x", encoding="utf-8")
            (prof / "DevToolsActivePort").write_text("9222\n/devtools/browser/abc", encoding="utf-8")

            stubborn_proc = mock.MagicMock()
            stubborn_proc.pid = 3001
            stubborn_proc.children.return_value = []

            denied_proc1 = mock.MagicMock()
            denied_proc1.pid = 3002
            denied_proc1.children.return_value = []
            denied_proc1.terminate.side_effect = psutil.AccessDenied(pid=3002)

            denied_proc2 = mock.MagicMock()
            denied_proc2.pid = 3003
            denied_proc2.children.return_value = []
            denied_proc2.terminate.side_effect = psutil.AccessDenied(pid=3003)

            wait_calls: list[tuple] = []

            def fake_wait_procs(procs, timeout=None):
                wait_calls.append((list(procs), timeout))
                if len(wait_calls) == 1:
                    return ([], [stubborn_proc])
                return ([stubborn_proc], [])

            with (
                mock.patch.object(
                    browser,
                    "_matching_profile_procs",
                    return_value=[stubborn_proc, denied_proc1, denied_proc2],
                ),
                mock.patch("psutil.wait_procs", side_effect=fake_wait_procs),
                mock.patch.object(browser.logger, "warn") as m_warn,
            ):
                browser.release_profile_locks(prof)

            stubborn_proc.kill.assert_called_once()
            self.assertEqual(len(wait_calls), 2, "Must call psutil.wait_procs again after kill()")
            self.assertEqual(wait_calls[1], ([stubborn_proc], 1.5))
            self.assertFalse((prof / "lockfile").exists())
            self.assertFalse((prof / "DevToolsActivePort").exists(), "Must clean up DevToolsActivePort")

            access_warns = [
                str(c.args[0]) for c in m_warn.call_args_list if c.args and "AccessDenied" in str(c.args[0])
            ]
            self.assertEqual(len(access_warns), 1, "AccessDenied warning must be deduplicated to 1 per call")

    def test_create_driver_reaps_service_process_when_constructor_raises(self):
        from app.engine import browser

        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "acc_fail_svc"

            failed_service = mock.MagicMock()
            failed_service.process.pid = 55100
            fallback_service = mock.MagicMock()
            fallback_service.process = None

            fake_svc_proc = mock.MagicMock()
            fake_svc_proc.is_running.return_value = True
            fake_svc_proc.status.return_value = "running"
            fake_child_proc = mock.MagicMock()
            fake_child_proc.is_running.return_value = True
            fake_child_proc.status.return_value = "running"
            fake_svc_proc.children.return_value = [fake_child_proc]

            fake_drv = mock.MagicMock()

            with (
                mock.patch.object(browser, "release_profile_locks"),
                mock.patch.object(browser, "EdgeService", side_effect=[failed_service, fallback_service]),
                mock.patch.object(
                    browser.webdriver,
                    "Edge",
                    side_effect=[RuntimeError("session failed"), fake_drv],
                ),
                mock.patch("psutil.Process", return_value=fake_svc_proc) as m_proc,
                mock.patch("psutil.wait_procs", return_value=([fake_svc_proc, fake_child_proc], [])),
            ):
                drv = browser.create_driver(prof, mode="background_window", engine="edge")

            self.assertIs(drv, fake_drv)
            failed_service.stop.assert_called_once()
            m_proc.assert_called_once_with(55100)
            fake_svc_proc.terminate.assert_called_once()
            fake_child_proc.terminate.assert_called_once()

    def test_main_cli_run_and_cli_inspect_assign_kill_on_close_job(self):
        import main as main_mod

        with (
            mock.patch.object(sys, "argv", ["main.py", "--cli-inspect", "acc1"]),
            mock.patch.object(main_mod, "_assign_kill_on_close_job") as m_job,
            mock.patch.object(main_mod.orchestrator, "inspect_account", return_value={"ok": True}),
            mock.patch.object(main_mod, "_shutdown_orchestrator"),
            mock.patch.object(main_mod.logger, "close"),
            mock.patch("builtins.print"),
        ):
            with self.assertRaises(SystemExit) as ctx:
                main_mod.main()
            self.assertEqual(ctx.exception.code, 0)
            m_job.assert_called_once()

        with (
            mock.patch.object(sys, "argv", ["main.py", "--cli-run", "acc1"]),
            mock.patch.object(main_mod, "_assign_kill_on_close_job") as m_job2,
            mock.patch.object(main_mod.orchestrator, "run_pipeline", return_value={"ok": True}),
            mock.patch.object(main_mod, "_shutdown_orchestrator"),
            mock.patch.object(main_mod.logger, "close"),
            mock.patch("builtins.print"),
        ):
            with self.assertRaises(SystemExit) as ctx2:
                main_mod.main()
            self.assertEqual(ctx2.exception.code, 0)
            m_job2.assert_called_once()


if __name__ == "__main__":
    unittest.main()
