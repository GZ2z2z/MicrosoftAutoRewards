# -*- coding: utf-8 -*-
"""Regression tests for v2.1.1 fixes:
1. claimer.py: Fluent UI drawer without role='dialog' and trigger badge exclusion.
2. inspector.py: DOM fallback merges DAPI check-in & Read-to-Earn over lagging 0/1 web tile.
3. solvers.py: BingQA quiz advances via .btq_nxtQues/.btq_viewRes while options stay visible,
   and RewardsDO/ML2G76/rnoreward=1 URL offers trigger SERP click-through.
4. daily_tasks.py: incomplete pre_snap (< daily_set_target) triggers fresh dashboard parse,
   and non-link button cards can be clicked natively.
"""

from __future__ import annotations

import unittest
from unittest import mock

from app.models import CardTask, DailySnapshot
from tests._helpers import isolated_config_env


class _FakeEl:
    def __init__(self, text="", tag="button", displayed=True, attrs=None, el_id="e1"):
        self.text = text
        self.tag_name = tag
        self._displayed = displayed
        self._attrs = dict(attrs or {})
        self.id = el_id

    def is_displayed(self):
        return self._displayed

    def get_attribute(self, name):
        return self._attrs.get(name)


class TestClaimerRegression(unittest.TestCase):
    def test_claimer_finds_button_in_non_dialog_drawer_and_skips_trigger_badge(self):
        from app.engine import claimer

        trigger_badge = _FakeEl(text="3\n可领取", tag="button", el_id="trig")
        inner_claim = _FakeEl(text="领取积分", tag="button", el_id="btn_claim")
        close_btn = _FakeEl(text="关闭", tag="button", el_id="btn_close")
        drawer_state = {"open": False, "claimed": False}

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://rewards.bing.com/dashboard"

        def fake_find_elements(by, sel):
            # Simulate Fluent UI portal WITHOUT role='dialog' (only global button selector matches)
            if "role='dialog'" in sel and "Drawer" in sel:
                return []
            if sel == "button, [role='button'], a":
                return [trigger_badge]
            if sel == "button, [role='button']":
                if drawer_state["open"] and not drawer_state["claimed"]:
                    return [trigger_badge, inner_claim, close_btn]
                return [trigger_badge]
            return []

        fake_driver.find_elements.side_effect = fake_find_elements
        fake_driver.execute_script.return_value = 1

        def fake_native_click(driver, el, **kwargs):
            if el is trigger_badge:
                drawer_state["open"] = True
                return True
            if el is inner_claim:
                drawer_state["claimed"] = True
                return True
            return True

        fake_inspector = mock.MagicMock()
        fake_inspector._parse_dashboard.side_effect = [
            {"claimablePoints": 3, "totalPoints": 1166},
            {"claimablePoints": 0, "totalPoints": 1169},
        ]

        with (
            mock.patch.object(claimer, "native_click", side_effect=fake_native_click) as m_click,
            mock.patch.object(claimer, "human_sleep", return_value=False),
            mock.patch.object(claimer, "wait_for_document_ready", return_value=True),
        ):
            res = claimer.claim_available_points(fake_driver, fake_inspector, pre_claimable=3)

        self.assertEqual(res["claimed"], 3)
        self.assertEqual(res["remaining"], 0)
        self.assertEqual(res["clicked"], 1)
        clicked_els = [c.args[1] for c in m_click.call_args_list]
        self.assertIn(trigger_badge, clicked_els)
        self.assertIn(inner_claim, clicked_els)
        self.assertEqual(clicked_els.count(trigger_badge), 1, "Must not re-click '3 可领取' badge as claim button")


class TestInspectorDomFallbackDapiMerge(unittest.TestCase):
    def test_dom_fallback_merges_dapi_checkin_over_lagging_web_tile(self):
        from app.config import get_mobile_oauth_file, resolve_profile_dir
        from app.engine import inspector as insp_mod

        with isolated_config_env():
            acc = {"id": "us_acc", "name": "US", "email": "us@example.com", "profile_dir": "profiles/us_acc"}
            prof = resolve_profile_dir(acc)
            prof.mkdir(parents=True, exist_ok=True)
            get_mobile_oauth_file(acc["id"], prof).write_bytes(b"dummy")

            fake_driver = mock.MagicMock()
            fake_driver.current_url = "https://rewards.bing.com/dashboard"

            insp = insp_mod.RewardsInspector(fake_driver, acc)
            dash_data = {
                "accountName": "US User",
                "totalPoints": 1166,
                "streakDays": 87,
                "claimablePoints": 0,
                "dailySetCards": [
                    {"title": "C1", "points": 10, "completed": True, "locked": False, "url": "https://www.bing.com/search?q=1"},
                    {"title": "C2", "points": 10, "completed": True, "locked": False, "url": "https://www.bing.com/search?q=2"},
                    {"title": "C3", "points": 10, "completed": True, "locked": False, "url": "https://www.bing.com/search?q=3"},
                ],
                "activities": {
                    "dailySet": {"current": 3, "target": 3, "streak": 87},
                    "edgeBrowse": {"current": 30, "target": 30, "streak": 3},
                    # Web tile lags at 0/1 even though DAPI check-in already succeeded
                    "mobileApp": {"current": 0, "target": 1, "streak": 7},
                },
            }
            earn_bundle = {
                "earn": {"earnDailyCards": [], "punchCards": [], "streakTiles": {}},
                "breakdown": {"current": 60, "max": 60},
            }
            dapi_summary = {
                "oauth_ready": True,
                "country": "us",
                "checkin_available": True,
                "checkin_completed": True,
                "checkin_current": 1,
                "checkin_target": 1,
                "checkin_streak": 3,
                "read_to_earn_current": 30,
                "read_to_earn_max": 30,
            }

            with (
                mock.patch.object(insp_mod, "fetch_getuserinfo_in_browser", return_value=None),
                mock.patch.object(insp_mod, "save_web_cookies_from_driver", return_value=0),
                mock.patch.object(insp, "_parse_dashboard", return_value=dash_data),
                mock.patch.object(insp, "_parse_earn_page", return_value=earn_bundle),
                mock.patch.object(insp, "_fetch_dapi_summary_best_effort", return_value=dapi_summary),
            ):
                snap = insp.fetch_full_snapshot(save_cache=False)

            self.assertTrue(snap.mobile_checkin.completed)
            self.assertEqual(snap.mobile_checkin.current, 1)
            self.assertEqual(snap.mobile_checkin.streak_days, 7)
            self.assertEqual(snap.mobile_checkin.read_to_earn_current, 30)
            self.assertEqual(snap.mobile_checkin.read_to_earn_max, 30)
            self.assertTrue(snap.all_completed, f"Unexpected missing_tasks: {snap.missing_tasks}")
            self.assertEqual(snap.missing_tasks, [])


class TestSolversAndDailyTasksRegression(unittest.TestCase):
    def test_solve_quiz_advances_btq_next_while_options_stay_visible(self):
        from app.engine import solvers

        opt_q1 = _FakeEl(text="克里姆林宫", tag="a", el_id="opt1")
        next_q1 = _FakeEl(text="下一题", tag="button", el_id="nxt1")
        opt_q2 = _FakeEl(text="圣瓦西里大教堂", tag="a", el_id="opt2")
        view_res = _FakeEl(text="查看结果", tag="button", el_id="res1")

        # State machine: q1_unanswered -> q1_answered (opt STILL visible + next visible!) -> q2_unanswered -> q2_answered -> done
        state = {"step": "q1_unanswered"}

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://www.bing.com/search?q=red+square&form=dsetqu"

        def fake_find_elements(by, sel):
            if sel == ".btq_quesP":
                return [_FakeEl(tag="div", el_id="quesp")]
            if ".btq_nxtQues" in sel or ".btq_viewRes" in sel:
                if state["step"] == "q1_answered":
                    return [next_q1]
                if state["step"] == "q2_answered":
                    return [view_res]
                return []
            if ".btq_opts" in sel:
                if state["step"] in ("q1_unanswered", "q1_answered"):
                    return [opt_q1]
                if state["step"] in ("q2_unanswered", "q2_answered"):
                    return [opt_q2]
                return []
            return []

        def fake_exec(script, *args):
            if "__quiz_done__" in script:
                return "__quiz_done__" if state["step"] == "done" else ""
            return None

        def fake_native_click(driver, el, **kwargs):
            if el is opt_q1 and state["step"] == "q1_unanswered":
                state["step"] = "q1_answered"
                return True
            if el is next_q1 and state["step"] == "q1_answered":
                state["step"] = "q2_unanswered"
                return True
            if el is opt_q2 and state["step"] == "q2_unanswered":
                state["step"] = "q2_answered"
                return True
            if el is view_res and state["step"] == "q2_answered":
                state["step"] = "done"
                return True
            return False

        fake_driver.find_elements.side_effect = fake_find_elements
        fake_driver.execute_script.side_effect = fake_exec

        with (
            mock.patch.object(solvers, "native_click", side_effect=fake_native_click),
            mock.patch.object(solvers, "human_sleep", return_value=False),
            mock.patch.object(solvers, "_wake_bing_rewards_badge") as m_wake,
        ):
            ok = solvers.solve_quiz(fake_driver)

        self.assertTrue(ok)
        self.assertEqual(state["step"], "done", "solve_quiz must advance through Next and View Results even when options remain visible")
        m_wake.assert_called_once()

    def test_rewardsdo_ml2g76_url_offer_triggers_serp_clickthrough(self):
        from app.engine import solvers

        serp_link = _FakeEl(text="日本樱花预测", tag="a", el_id="serp1")
        fake_driver = mock.MagicMock()
        fake_driver.current_url = (
            "https://www.bing.com/search?q=%e6%97%a5%e6%9c%ac%e6%a8%b1%e8%8a%b1"
            "&form=ML2G76&OCID=ML2G76&PUBL=RewardsDO&CREA=ML2G76&rnoreward=1"
        )
        fake_driver.current_window_handle = "h1"
        fake_driver.window_handles = ["h1"]

        def fake_find(by, sel):
            if "li.b_algo" in sel:
                return [serp_link]
            return []

        fake_driver.find_elements.side_effect = fake_find

        with (
            mock.patch.object(solvers, "simulate_scroll"),
            mock.patch.object(solvers, "_wake_bing_rewards_badge"),
            mock.patch.object(solvers, "human_sleep", return_value=False),
            mock.patch.object(solvers, "native_click", return_value=True) as m_click,
        ):
            solvers._trigger_bing_search_offer_engagement(fake_driver)

        clicked_els = [c.args[1] for c in m_click.call_args_list]
        self.assertIn(serp_link, clicked_els, "RewardsDO/ML2G76 URL offer must perform organic SERP click-through")

    def test_run_daily_set_reparses_when_pre_snap_has_fewer_cards_than_target(self):
        from app.engine import daily_tasks

        incomplete_pre = DailySnapshot(
            daily_set_current=1,
            daily_set_target=3,
            daily_set_cards=[
                CardTask(title="C1", points=10, completed=True),
                CardTask(title="C2", points=10, completed=False),
            ],
        )
        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://rewards.bing.com/dashboard"
        fake_inspector = mock.MagicMock()
        fake_inspector._parse_dashboard.return_value = {
            "dailySetCards": [
                {"title": "C1", "points": 10, "completed": True, "locked": False, "url": "https://www.bing.com/search?q=1"},
                {"title": "C2", "points": 10, "completed": False, "locked": False, "url": "https://www.bing.com/search?q=2"},
                {"title": "每日投票", "points": 10, "completed": False, "locked": False, "url": ""},
            ]
        }

        executed_titles = []
        with (
            mock.patch.object(
                daily_tasks,
                "_click_card_and_execute",
                side_effect=lambda drv, card, *a, **kw: executed_titles.append(card.title) or True,
            ),
            mock.patch.object(daily_tasks, "_verify_card_completed_via_api", return_value=True),
            mock.patch.object(daily_tasks, "_extract_api_promos", return_value=None),
            mock.patch.object(daily_tasks, "human_sleep", return_value=False),
        ):
            daily_tasks.run_daily_set(fake_driver, fake_inspector, pre_snap=incomplete_pre)

        self.assertGreaterEqual(fake_inspector._parse_dashboard.call_count, 1)
        self.assertEqual(executed_titles, ["C2", "每日投票"])

    def test_inspector_daily_set_allows_refer_card_links(self):
        from pathlib import Path

        src = (Path(__file__).resolve().parent.parent / "app" / "engine" / "inspector.py").read_text(encoding="utf-8")
        idx_start = src.index("// 6. Daily Set section cards")
        idx_end = src.index("return result;", idx_start)
        daily_section = src[idx_start:idx_end]
        self.assertNotIn("href.includes('/refer')", daily_section, "Daily Set parser must allow /refer cards like '将推荐转化为奖励'")


class TestHeadlessAndDailyRetryCap(unittest.TestCase):
    def test_legacy_api_first_inspect_stripped_from_config(self):
        import json
        import app.config as cfg_mod

        with isolated_config_env():
            cfg_mod.CONFIG_FILE.write_text(
                json.dumps({"browser": {"api_first_inspect": True, "edge_browse_mode": "headless"}}),
                encoding="utf-8",
            )
            loaded = cfg_mod.load_config()
            self.assertNotIn("api_first_inspect", loaded["browser"])
            persisted = json.loads(cfg_mod.CONFIG_FILE.read_text(encoding="utf-8"))
            self.assertNotIn("api_first_inspect", persisted["browser"])

    def test_pipeline_mode_honors_headless_and_edge_done(self):
        from app.engine import orchestrator as orch_mod

        # Explicit headless NEVER flips to background_window even with edge_browse enabled
        self.assertEqual(
            orch_mod._resolve_pipeline_browser_mode(
                {"headless_for_tasks": True, "edge_browse_mode": "headless"},
                silent=True,
                run_set={"daily_set", "edge_browse"},
            ),
            "headless",
        )
        # When edge_browse is already completed today, even background_window config uses headless
        self.assertEqual(
            orch_mod._resolve_pipeline_browser_mode(
                {"headless_for_tasks": True, "edge_browse_mode": "background_window"},
                silent=True,
                run_set={"daily_set", "edge_browse"},
                edge_already_done=True,
            ),
            "headless",
        )

    def test_max_one_retry_per_day_blocks_third_scheduled_attempt(self):
        from datetime import date
        import app.config as cfg_mod
        from app.engine import orchestrator as orch_mod
        from app.scheduler import daemon

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {"id": "cap_acc", "name": "Cap", "email": "cap@e.com", "profile_dir": "profiles/cap_acc", "enabled": True}
            ]
            cfg["active_account_id"] = "cap_acc"
            cfg["schedule"]["time"] = "00:00"
            cfg["schedule"]["random_jitter_min"] = 0
            cfg["schedule"]["retry_interval_min"] = 10
            cfg["schedule"]["max_daily_attempts"] = 2
            cfg_mod.save_config(cfg)

            incomplete_snap = DailySnapshot(
                timestamp=f"{date.today().isoformat()} 07:00:00",
                account_id="cap_acc",
                total_points=500,
                all_completed=False,
                missing_tasks=["每日活动 (2/3)"],
            )

            # Attempt 1 (initial run) -> fails to complete -> 1 retry still allowed once interval elapses
            st1 = orch_mod._save_account_status("cap_acc", incomplete_snap, gained=10, increment_attempt=True)
            self.assertEqual(st1["daily_attempts"], 1)
            self.assertFalse(st1["daily_limit_reached"])
            # Backdate last_attempt_at by 2 hours so retry interval has elapsed
            st1["last_attempt_at"] = "2020-01-01 00:00:00"
            cfg_mod.atomic_write_json(cfg_mod.get_status_file("cap_acc"), st1)
            self.assertTrue(
                daemon._should_run_account_now("cap_acc", cfg["schedule"], force=False),
                "Exactly 1 retry must be allowed after first unfinished run",
            )

            # Attempt 2 (the 1 allowed retry) -> still unfinished -> forbidden for the rest of today!
            st2 = orch_mod._save_account_status("cap_acc", incomplete_snap, gained=0, increment_attempt=True)
            self.assertEqual(st2["daily_attempts"], 2)
            self.assertTrue(st2["daily_limit_reached"])
            st2["last_attempt_at"] = "2020-01-01 00:00:00"
            cfg_mod.atomic_write_json(cfg_mod.get_status_file("cap_acc"), st2)
            self.assertFalse(
                daemon._should_run_account_now("cap_acc", cfg["schedule"], force=False),
                "Must forbid running again today after 1 initial run + 1 retry both failed",
            )

            # Defense-in-depth inside run_pipeline(silent=True): refuses to launch browser
            orch = orch_mod.RewardsOrchestrator()
            with mock.patch.object(
                orch_mod, "create_driver", side_effect=AssertionError("Must NOT launch browser once daily cap reached")
            ):
                res = orch.run_pipeline(account_id="cap_acc", silent=True)
            self.assertIsNone(res)


if __name__ == "__main__":
    unittest.main()
