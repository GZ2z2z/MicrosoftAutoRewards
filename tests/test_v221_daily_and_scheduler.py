# -*- coding: utf-8 -*-
"""
Unit tests for v2.2.1 fixes:
1. Dual-scheduler deadlock fix (app/scheduler/daemon.py):
   - Launch protection (auto_run_on_launch=False past scheduled time) skips initial-run
     accounts (daily_attempts == 0) while automatically taking over cooldown-ready retry
     accounts (daily_attempts >= 1, incomplete, elapsed >= retry_interval_min).
   - Accounts still within retry cooldown (< retry_interval_min) stay idle.
   - Manual cancel (_manual_cancel_date == today) skips ALL accounts (initial + retry).
2. Daily activity URL Offer reliability (app/engine/daily_tasks.py & app/engine/solvers.py):
   - _click_card_and_execute() waits for document readiness after switching to new tab
     (both native click and window.open fallback) before calling solve_page_activities().
   - _trigger_bing_search_offer_engagement() tightens page_load_timeout (12s), handles
     TimeoutException via window.stop() + WARN log without hanging, restores timeout (45s),
     supports safe fallback selectors on non-b_algo SERP pages (excluding rewards/login/logout),
     and triggers focus + micro-scroll after returning to the Bing search tab.
3. Version visibility (v2.2.1):
   - app.config.APP_VERSION == "2.2.1"
   - main.py startup log and --dry-check expose APP_VERSION
   - app/ui/web/index.html displays v2.2.1 in sidebar subtitle
"""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from selenium.common.exceptions import TimeoutException

import app.config as cfg_mod
from app.models import CardTask
from tests._helpers import isolated_config_env

ROOT_DIR = Path(__file__).resolve().parent.parent


class _FakeLink:
    def __init__(self, href: str = "", text: str = "Link", displayed: bool = True, tag: str = "a"):
        self._href = href
        self.text = text
        self._displayed = displayed
        self.tag_name = tag

    def is_displayed(self):
        return self._displayed

    def get_attribute(self, name: str):
        if name == "href":
            return self._href
        return None


class TestDualSchedulerDeadlockFix(unittest.TestCase):
    def _write_status(self, account_id: str, payload: dict) -> None:
        sf = cfg_mod.get_status_file(account_id)
        sf.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    def test_launch_protection_skips_initial_run_but_takes_over_ready_retry_and_respects_manual_cancel(self):
        from app.scheduler import daemon

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "acc_unrun", "name": "Unrun", "email": "u@e.com", "profile_dir": "profiles/acc_unrun", "enabled": True},
                {"id": "acc_retry_ready", "name": "Ready", "email": "r@e.com", "profile_dir": "profiles/acc_retry_ready", "enabled": True},
                {"id": "acc_retry_cool", "name": "Cooling", "email": "c@e.com", "profile_dir": "profiles/acc_retry_cool", "enabled": True},
                {"id": "acc_done", "name": "Done", "email": "d@e.com", "profile_dir": "profiles/acc_done", "enabled": True},
                {"id": "acc_capped", "name": "Capped", "email": "x@e.com", "profile_dir": "profiles/acc_capped", "enabled": True},
            ]
            cfg["schedule"].update(
                {
                    "enabled": True,
                    "time": "06:00",
                    "random_jitter_min": 0,
                    "retry_interval_min": 60,
                    "max_daily_attempts": 2,
                    "auto_run_on_launch": False,
                    "account_gap_min": 0,
                    "account_gap_max": 0,
                }
            )
            cfg_mod.save_config(cfg)

            now = datetime(2026, 12, 6, 9, 45, 0)
            today_str = now.date().isoformat()

            # 1. acc_unrun: daily_attempts == 0 (never ran today)
            self._write_status(
                "acc_unrun",
                {
                    "date": today_str,
                    "completed": False,
                    "daily_attempts": 0,
                    "last_attempt_at": None,
                    "missing_tasks": ["每日活动 (0/3)"],
                },
            )
            # 2. acc_retry_ready: ran once 80 min ago (>= 60 min cooldown), incomplete
            self._write_status(
                "acc_retry_ready",
                {
                    "date": today_str,
                    "completed": False,
                    "daily_attempts": 1,
                    "last_attempt_at": (now - timedelta(minutes=80)).strftime("%Y-%m-%d %H:%M:%S"),
                    "missing_tasks": ["每日活动 (2/3)"],
                },
            )
            # 3. acc_retry_cool: ran once 37 min ago (< 60 min cooldown), incomplete
            self._write_status(
                "acc_retry_cool",
                {
                    "date": today_str,
                    "completed": False,
                    "daily_attempts": 1,
                    "last_attempt_at": (now - timedelta(minutes=37)).strftime("%Y-%m-%d %H:%M:%S"),
                    "missing_tasks": ["每日活动 (2/3)"],
                },
            )
            # 4. acc_done: already completed today
            self._write_status(
                "acc_done",
                {
                    "date": today_str,
                    "completed": True,
                    "daily_attempts": 1,
                    "last_attempt_at": (now - timedelta(minutes=120)).strftime("%Y-%m-%d %H:%M:%S"),
                    "missing_tasks": [],
                },
            )
            # 5. acc_capped: already hit max_daily_attempts (2/2)
            self._write_status(
                "acc_capped",
                {
                    "date": today_str,
                    "completed": False,
                    "daily_attempts": 2,
                    "last_attempt_at": (now - timedelta(minutes=120)).strftime("%Y-%m-%d %H:%M:%S"),
                    "missing_tasks": ["每日活动 (2/3)"],
                },
            )

            d = daemon.DailySchedulerDaemon()
            sched = cfg["schedule"]

            # GUI launched at 09:45 (past 06:00) with auto_run_on_launch=False -> launch skip active
            self.assertTrue(d._evaluate_launch_skip(sched, now=now))
            self.assertTrue(d.is_launch_skip_active(sched, now=now))
            self.assertTrue(d.should_skip_scheduled_tick(sched, now=now))

            ran_accounts: list[str] = []

            def fake_run(account_id, silent=True, force=False):
                ran_accounts.append(account_id)
                return {"account_id": account_id}

            with (
                mock.patch.object(daemon, "_quick_network_ok", return_value=True),
                mock.patch.object(type(daemon.orchestrator), "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch.object(daemon.orchestrator, "is_account_logging_in", return_value=False),
                mock.patch.object(daemon.orchestrator, "run_pipeline", side_effect=fake_run),
            ):
                code = d._check_and_run(cfg=cfg, now=now)

            self.assertEqual(code, 0)
            self.assertEqual(
                ran_accounts,
                ["acc_retry_ready"],
                "Launch protection must skip daily_attempts==0 and cooling accounts, but auto-run cooldown-ready retry accounts",
            )

            # Once acc_retry_cool's cooldown reaches 60 min (25 min later), daemon picks it up too!
            later = now + timedelta(minutes=25)
            ran_accounts.clear()
            with (
                mock.patch.object(daemon, "_quick_network_ok", return_value=True),
                mock.patch.object(type(daemon.orchestrator), "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch.object(daemon.orchestrator, "is_account_logging_in", return_value=False),
                mock.patch.object(daemon.orchestrator, "run_pipeline", side_effect=fake_run),
            ):
                code2 = d._check_and_run(cfg=cfg, now=later)

            self.assertEqual(code2, 0)
            self.assertEqual(
                ran_accounts,
                ["acc_retry_ready", "acc_retry_cool"],
                "Cooling retry account must be picked up once elapsed >= retry_interval_min",
            )

            # Manual cancel today -> BOTH daily_attempts==0 AND cooldown-ready retry accounts MUST be skipped!
            d._manual_cancel_date = today_str
            ran_accounts.clear()
            with (
                mock.patch.object(daemon, "_quick_network_ok", return_value=True),
                mock.patch.object(type(daemon.orchestrator), "is_running", new_callable=mock.PropertyMock, return_value=False),
                mock.patch.object(daemon.orchestrator, "is_account_logging_in", return_value=False),
                mock.patch.object(daemon.orchestrator, "run_pipeline", side_effect=fake_run),
            ):
                code3 = d._check_and_run(cfg=cfg, now=later)

            self.assertEqual(code3, 0)
            self.assertEqual(
                ran_accounts,
                [],
                "Manual cancel today must suppress ALL auto-scheduled runs including retries",
            )


class TestDailyCardAndSerpOfferReliability(unittest.TestCase):
    def test_trigger_bing_search_offer_handles_external_timeout_with_window_stop_and_restores_timeout(self):
        from app.engine import solvers

        serp_link = _FakeLink(href="https://www.visitmelbourne.com/summer-outdoors", text="Melbourne Summer")
        fake_driver = mock.MagicMock()
        fake_driver.current_url = (
            "https://www.bing.com/search?q=%e5%a2%a8%e5%b0%94%e6%9c%ac%e5%a4%8f%e6%97%a5%e6%88%b7%e5%a4%96"
            "&FORM=tgrew4&filters=sid:%22ba584649-d464-4610-8570-c05ae11a2d15%22&rnoreward=1"
        )
        fake_driver.current_window_handle = "bing_tab"
        fake_driver.window_handles = ["bing_tab"]
        fake_driver.timeouts = mock.MagicMock()
        fake_driver.timeouts.page_load = 45

        timeout_calls: list[float] = []
        fake_driver.set_page_load_timeout.side_effect = lambda val: timeout_calls.append(float(val))

        exec_scripts: list[str] = []

        def fake_exec(script, *args):
            exec_scripts.append(script)
            if "document.readyState" in script:
                raise TimeoutException("Timed out receiving message from renderer: 12.000")
            return None

        fake_driver.execute_script.side_effect = fake_exec

        closed_tabs: list[str] = []

        def fake_close():
            cur = fake_driver.switch_to.window.call_args.args[0]
            closed_tabs.append(cur)
            if cur in fake_driver.window_handles:
                fake_driver.window_handles.remove(cur)

        fake_driver.close.side_effect = fake_close
        fake_driver.find_elements.side_effect = lambda by, sel: [serp_link] if "li.b_algo" in sel else []

        def fake_native_click(drv, el, **kw):
            drv.window_handles = ["bing_tab", "ext_tab"]
            return True

        with (
            mock.patch.object(solvers, "simulate_scroll") as m_scroll,
            mock.patch.object(solvers, "_wake_bing_rewards_badge"),
            mock.patch.object(solvers, "human_sleep", return_value=False),
            mock.patch.object(solvers, "native_click", side_effect=fake_native_click),
            mock.patch.object(solvers.logger, "warn") as m_warn,
        ):
            solvers._trigger_bing_search_offer_engagement(fake_driver)

        # Must tighten to 12s before click and restore to 45s in finally
        self.assertGreaterEqual(len(timeout_calls), 2)
        self.assertEqual(timeout_calls[0], float(solvers.EXTERNAL_LINK_PAGE_LOAD_TIMEOUT))
        self.assertEqual(timeout_calls[-1], 45.0)
        # Must call window.stop() on TimeoutException and log WARN
        self.assertTrue(any("window.stop()" in s for s in exec_scripts), "Must invoke window.stop() on external TimeoutException")
        self.assertTrue(m_warn.called, "Must log a [WARN] message when external link times out")
        # Must close external tab, switch back to bing_tab, and focus + micro-scroll
        self.assertIn("ext_tab", closed_tabs)
        self.assertEqual(fake_driver.switch_to.window.call_args.args[0], "bing_tab")
        self.assertTrue(any("window.focus()" in s for s in exec_scripts), "Must activate focus after returning to Bing tab")
        self.assertGreaterEqual(m_scroll.call_count, 2, "Must perform micro-scroll after returning to Bing search offer tab")

    def test_trigger_bing_search_offer_uses_safe_fallback_selectors_excluding_auth_and_rewards(self):
        from app.engine import solvers

        bad_rewards = _FakeLink(href="https://rewards.bing.com/dashboard", text="Rewards")
        bad_logout = _FakeLink(href="https://login.live.com/logout.srf", text="Logout")
        safe_entity = _FakeLink(href="https://www.australia.com/en/places/melbourne.html", text="Melbourne Guide")

        fake_driver = mock.MagicMock()
        fake_driver.current_url = (
            "https://www.bing.com/search?q=melbourne&FORM=tgrew4&filters=sid:%22abc%22&rnoreward=1"
        )
        fake_driver.current_window_handle = "bing_tab"
        fake_driver.window_handles = ["bing_tab"]
        fake_driver.timeouts = mock.MagicMock()
        fake_driver.timeouts.page_load = 45
        fake_driver.execute_script.return_value = "complete"

        def fake_find(by, sel):
            if "li.b_algo" in sel:
                return []
            if ".b_entityTP" in sel or "#b_results a[href^='http']" in sel:
                return [bad_rewards, bad_logout, safe_entity]
            return []

        fake_driver.find_elements.side_effect = fake_find

        # Speed up polling loop by advancing monotonic clock via interruptible_sleep side_effect
        clock = {"t": 100.0}

        def fake_monotonic():
            return clock["t"]

        def fake_isleep(sec, stop_event=None):
            clock["t"] += max(sec, 1.0)
            return False

        with (
            mock.patch.object(solvers.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(solvers, "interruptible_sleep", side_effect=fake_isleep),
            mock.patch.object(solvers, "simulate_scroll"),
            mock.patch.object(solvers, "_wake_bing_rewards_badge"),
            mock.patch.object(solvers, "human_sleep", return_value=False),
            mock.patch.object(solvers, "native_click", return_value=True) as m_click,
        ):
            solvers._trigger_bing_search_offer_engagement(fake_driver)

        clicked = [c.args[1] for c in m_click.call_args_list]
        self.assertEqual(clicked, [safe_entity], "Fallback selector must pick safe entity link and skip rewards/logout links")

    def test_click_card_and_execute_waits_for_document_ready_before_solving_for_native_and_window_open(self):
        from app.engine import daily_tasks

        card = CardTask(
            title="墨尔本夏日户外",
            points=10,
            url="https://www.bing.com/search?q=melbourne&FORM=tgrew4&rnoreward=1",
        )

        # Case 1: Native click opens a new tab -> wait_for_document_ready called BEFORE solve_page_activities
        call_order_1: list[str] = []
        fake_driver = mock.MagicMock()
        fake_driver.current_window_handle = "dash_tab"
        fake_driver.window_handles = ["dash_tab"]
        fake_driver.current_url = "https://rewards.bing.com/dashboard"

        link_el = _FakeLink(href=card.url, text=card.title)
        fake_driver.find_elements.return_value = [link_el]

        def fake_native_click(drv, el, **kw):
            drv.window_handles = ["dash_tab", "offer_tab"]
            return True

        def fake_switch(h):
            if h == "offer_tab":
                fake_driver.current_url = card.url
            else:
                fake_driver.current_url = "https://rewards.bing.com/dashboard"

        fake_driver.switch_to.window.side_effect = fake_switch

        with (
            mock.patch.object(daily_tasks, "native_click", side_effect=fake_native_click),
            mock.patch.object(daily_tasks, "human_sleep", return_value=False),
            mock.patch.object(
                daily_tasks,
                "wait_for_document_ready",
                side_effect=lambda drv, timeout=15, stop_event=None: call_order_1.append(f"ready:{timeout}") or True,
            ),
            mock.patch.object(
                daily_tasks,
                "solve_page_activities",
                side_effect=lambda drv, stop_event=None: call_order_1.append("solve") or "browse",
            ),
        ):
            ok1 = daily_tasks._click_card_and_execute(fake_driver, card, daily_tasks.DASHBOARD_URL)

        self.assertTrue(ok1)
        self.assertEqual(call_order_1, ["ready:12", "solve"])

        # Case 2: Native click doesn't open new tab -> window.open fallback logs [INFO] and waits for ready before solve
        call_order_2: list[str] = []
        fake_driver2 = mock.MagicMock()
        fake_driver2.current_window_handle = "dash_tab"
        fake_driver2.window_handles = ["dash_tab"]
        fake_driver2.current_url = "https://rewards.bing.com/dashboard"
        fake_driver2.find_elements.return_value = [link_el]

        def fake_exec2(script, *args):
            if "window.open" in script:
                fake_driver2.window_handles = ["dash_tab", "fallback_tab"]
            return None

        def fake_switch2(h):
            if h == "fallback_tab":
                fake_driver2.current_url = card.url
            else:
                fake_driver2.current_url = "https://rewards.bing.com/dashboard"

        fake_driver2.execute_script.side_effect = fake_exec2
        fake_driver2.switch_to.window.side_effect = fake_switch2

        with (
            mock.patch.object(daily_tasks, "native_click", return_value=True),
            mock.patch.object(daily_tasks, "human_sleep", return_value=False),
            mock.patch.object(daily_tasks.logger, "info") as m_info,
            mock.patch.object(
                daily_tasks,
                "wait_for_document_ready",
                side_effect=lambda drv, timeout=15, stop_event=None: call_order_2.append(f"ready:{timeout}") or True,
            ),
            mock.patch.object(
                daily_tasks,
                "solve_page_activities",
                side_effect=lambda drv, stop_event=None: call_order_2.append("solve") or "browse",
            ),
        ):
            ok2 = daily_tasks._click_card_and_execute(fake_driver2, card, daily_tasks.DASHBOARD_URL)

        self.assertTrue(ok2)
        self.assertEqual(call_order_2, ["ready:12", "solve"])
        info_msgs = [str(c.args[0]) for c in m_info.call_args_list if c.args]
        self.assertTrue(
            any("window.open" in m for m in info_msgs),
            f"window.open fallback must emit an [INFO] log; got {info_msgs}",
        )


class TestAppVersionV221(unittest.TestCase):
    def test_app_version_constant_and_ui_and_main_integration(self):
        self.assertEqual(cfg_mod.APP_VERSION, "2.2.2")

        html = (ROOT_DIR / "app" / "ui" / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("Desktop Automation · v2.2.2", html)

        main_src = (ROOT_DIR / "main.py").read_text(encoding="utf-8")
        self.assertIn("APP_VERSION", main_src)
        self.assertIn("Microsoft Rewards 桌面助手 v{APP_VERSION}", main_src)


if __name__ == "__main__":
    unittest.main()
