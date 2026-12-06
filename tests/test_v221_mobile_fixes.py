# -*- coding: utf-8 -*-
"""Regression tests for v2.2.1 mobile check-in cross-region & Read-to-Earn fixes:
1. Cross-region mismatch (web=cn/ZHCN + DAPI=us completed + web mob_tile 0/1) stays truthfully
   completed=False, current=0, region_mismatch=True in BOTH DOM fallback and API primary paths.
2. Same-region US lagging web tile preserves v2.2.0 DAPI merge behavior (no regression).
3. Orchestrator sets mobile_geo_blocked=True on cross-region mismatch so daemon skips futile loops.
4. Read-to-Earn:
   - _parse_dapi_me_summary matches only by offerid containing 'readarticle' and ignores stale
     previous-day last_updated 30/30 progress.
   - First article returning p=0 with earned_total==0 sets read_to_earn_checked=False so
     mobile_read_checked_date is not locked for the rest of the day, and run_mobile_checkin
     does not falsely report 30/30.
5. app/ui/web/app.js renders '待完成 · 跨区未同步' and truthful 0/1 subtitle instead of 100% green done.
"""

from __future__ import annotations

import json
import subprocess
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from app import config as cfg_mod
from app.models import DailySnapshot, MobileCheckInStatus
from tests._helpers import isolated_config_env


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        return self._payload


def _make_getuserinfo(market_token: str = "ZHCN", pc_max: int = 60, country_attr: str = ""):
    today_key = datetime.now().strftime("%m/%d/%Y")
    user_profile = {"name": "Test User"}
    if country_attr:
        user_profile["attributes"] = {"country": country_attr}
    return {
        "dashboard": {
            "userProfile": user_profile,
            "userStatus": {
                "availablePoints": 1334,
                "counters": {
                    "pcSearch": [
                        {
                            "name": f"{market_token}_pcsearch",
                            "pointProgress": pc_max,
                            "pointProgressMax": pc_max,
                            "attributes": {"point_progress_per_search": "3" if pc_max == 60 else "5"},
                        }
                    ]
                },
            },
            "streakCount": 88,
            "claimablePoints": 0,
            "dailySetPromotions": {
                today_key: [
                    {
                        "title": "Daily Card 1",
                        "pointProgress": 10,
                        "pointProgressMax": 10,
                        "complete": True,
                        "offerId": f"Gamification_DailySet_{market_token}_20261206_Child1",
                        "destinationUrl": f"https://www.bing.com/search?q=test&filters=BTDSUOID:%22Gamification_DailySet_{market_token}_20261206_Child1%22",
                    }
                ]
            },
            "morePromotions": [],
            "punchCards": [],
        }
    }


class TestCrossRegionMobileCheckinFixes(unittest.TestCase):
    def test_dom_fallback_cross_region_cn_vs_us_keeps_truthful_zero_of_one(self):
        from app.engine import inspector as insp_mod

        with isolated_config_env():
            acc = {"id": "cn_us_dom", "name": "BigAcc", "email": "big@qq.com", "profile_dir": "profiles/cn_us_dom"}
            prof = cfg_mod.resolve_profile_dir(acc)
            prof.mkdir(parents=True, exist_ok=True)
            cfg_mod.get_mobile_oauth_file(acc["id"], prof).write_bytes(b"dummy")

            fake_driver = mock.MagicMock()
            fake_driver.current_url = "https://rewards.bing.com/dashboard"
            insp = insp_mod.RewardsInspector(fake_driver, acc)

            dash_data = {
                "accountName": "波罗 迪亚",
                "totalPoints": 1334,
                "streakDays": 88,
                "claimablePoints": 0,
                "pageLang": "zh-CN",
                "hasChineseUi": True,
                "dailySetCards": [
                    {
                        "title": "每日活动1",
                        "points": 10,
                        "completed": True,
                        "locked": False,
                        "url": "https://www.bing.com/search?q=1&filters=BTDSUOID:%22Gamification_DailySet_ZHCN_20261206_Child1%22",
                    },
                    {"title": "每日活动2", "points": 10, "completed": True, "locked": False, "url": "https://www.bing.com/search?q=2"},
                    {"title": "每日活动3", "points": 10, "completed": True, "locked": False, "url": "https://www.bing.com/search?q=3"},
                ],
                "activities": {
                    "dailySet": {"current": 3, "target": 3, "streak": 88},
                    "edgeBrowse": {"current": 30, "target": 30, "streak": 4},
                    "mobileApp": {"current": 0, "target": 1, "streak": 0},
                },
            }
            earn_bundle = {
                "earn": {"earnDailyCards": [], "punchCards": [], "streakTiles": {}},
                "breakdown": {"current": 60, "max": 60, "raw": "必应搜索 60/60"},
            }
            dapi_summary = {
                "oauth_ready": True,
                "country": "us",
                "checkin_available": True,
                "checkin_completed": True,
                "checkin_current": 1,
                "checkin_target": 1,
                "checkin_streak": 4,
                "read_to_earn_current": 0,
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

            mc = snap.mobile_checkin
            self.assertTrue(mc.available)
            self.assertFalse(mc.completed)
            self.assertEqual(mc.current, 0)
            self.assertEqual(mc.target, 1)
            self.assertTrue(mc.dapi_completed)
            self.assertEqual(mc.dapi_country, "us")
            self.assertEqual(mc.web_country, "cn")
            self.assertTrue(mc.region_mismatch)
            self.assertFalse(snap.all_completed)
            self.assertEqual(len(snap.missing_tasks), 1)
            self.assertTrue(snap.missing_tasks[0].startswith("移动应用签到 (0/1"))
            self.assertIn("跨区未同步", snap.missing_tasks[0])

    def test_dom_fallback_cross_region_via_cn_60pts_chinese_ui_heuristic(self):
        from app.engine import inspector as insp_mod

        with isolated_config_env():
            acc = {"id": "cn_heur", "name": "CNHeur", "email": "cn@qq.com", "profile_dir": "profiles/cn_heur"}
            prof = cfg_mod.resolve_profile_dir(acc)
            prof.mkdir(parents=True, exist_ok=True)
            cfg_mod.get_mobile_oauth_file(acc["id"], prof).write_bytes(b"dummy")

            fake_driver = mock.MagicMock()
            fake_driver.current_url = "https://rewards.bing.com/dashboard"
            insp = insp_mod.RewardsInspector(fake_driver, acc)

            dash_data = {
                "accountName": "中文用户",
                "totalPoints": 1334,
                "streakDays": 10,
                "claimablePoints": 0,
                "hasChineseUi": True,
                "dailySetCards": [
                    {"title": "探索自然", "points": 10, "completed": True, "locked": False, "url": "https://www.bing.com/search?q=1"},
                ],
                "activities": {
                    "dailySet": {"current": 1, "target": 1, "streak": 10},
                    "mobileApp": {"current": 0, "target": 1, "streak": 0},
                },
            }
            earn_bundle = {
                "earn": {"earnDailyCards": [], "punchCards": [], "streakTiles": {}},
                "breakdown": {"current": 60, "max": 60, "raw": "必应搜索 60/60"},
            }
            dapi_summary = {
                "oauth_ready": True,
                "country": "us",
                "checkin_available": True,
                "checkin_completed": True,
                "checkin_current": 1,
                "checkin_target": 1,
                "checkin_streak": 4,
                "read_to_earn_current": 0,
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

            self.assertFalse(snap.mobile_checkin.completed)
            self.assertEqual(snap.mobile_checkin.current, 0)
            self.assertEqual(snap.mobile_checkin.web_country, "cn")
            self.assertEqual(snap.mobile_checkin.dapi_country, "us")
            self.assertTrue(snap.mobile_checkin.region_mismatch)

    def test_api_primary_path_cross_region_cn_vs_us_keeps_truthful_zero_of_one(self):
        from app.engine import inspector as insp_mod

        with isolated_config_env():
            acc = {"id": "cn_us_api", "name": "BigApi", "email": "bigapi@qq.com", "profile_dir": "profiles/cn_us_api"}
            prof = cfg_mod.resolve_profile_dir(acc)
            prof.mkdir(parents=True, exist_ok=True)
            cfg_mod.get_mobile_oauth_file(acc["id"], prof).write_bytes(b"dummy")

            fake_driver = mock.MagicMock()
            fake_driver.current_url = "https://rewards.bing.com/dashboard"
            insp = insp_mod.RewardsInspector(fake_driver, acc)

            web_data = _make_getuserinfo(market_token="ZHCN", pc_max=60)
            dapi_summary = {
                "oauth_ready": True,
                "country": "us",
                "checkin_available": True,
                "checkin_completed": True,
                "checkin_current": 1,
                "checkin_target": 1,
                "checkin_streak": 4,
                "read_to_earn_current": 15,
                "read_to_earn_max": 30,
            }
            extras = {
                "accountName": "波罗 迪亚",
                "claimablePoints": 0,
                "streakDays": 88,
                "pageLang": "zh-CN",
                "hasChineseUi": True,
                "activities": {
                    "edgeBrowse": {"current": 30, "target": 30, "streak": 4},
                    "mobileApp": {"current": 0, "target": 1, "streak": 0},
                },
            }

            with (
                mock.patch.object(insp_mod, "fetch_getuserinfo_in_browser", return_value=web_data),
                mock.patch.object(insp_mod, "save_web_cookies_from_driver", return_value=0),
                mock.patch.object(insp, "_fetch_dapi_summary_best_effort", return_value=dapi_summary),
                mock.patch.object(insp, "_read_dashboard_web_extras", return_value=extras),
            ):
                snap = insp.fetch_full_snapshot(save_cache=False)

            mc = snap.mobile_checkin
            self.assertTrue(mc.available)
            self.assertFalse(mc.completed)
            self.assertEqual(mc.current, 0)
            self.assertEqual(mc.target, 1)
            self.assertTrue(mc.dapi_completed)
            self.assertEqual(mc.dapi_country, "us")
            self.assertEqual(mc.web_country, "cn")
            self.assertTrue(mc.region_mismatch)
            self.assertEqual(mc.read_to_earn_current, 15)
            self.assertEqual(mc.read_to_earn_max, 30)
            self.assertFalse(snap.all_completed)
            self.assertTrue(any(t.startswith("移动应用签到 (0/1") for t in snap.missing_tasks))

    def test_same_region_us_lagging_tile_preserves_v220_merge_in_api_and_dom_paths(self):
        from app.engine import inspector as insp_mod

        with isolated_config_env():
            acc = {"id": "us_same", "name": "USAcc", "email": "us@example.com", "profile_dir": "profiles/us_same"}
            prof = cfg_mod.resolve_profile_dir(acc)
            prof.mkdir(parents=True, exist_ok=True)
            cfg_mod.get_mobile_oauth_file(acc["id"], prof).write_bytes(b"dummy")

            fake_driver = mock.MagicMock()
            fake_driver.current_url = "https://rewards.bing.com/dashboard"
            insp = insp_mod.RewardsInspector(fake_driver, acc)

            dapi_summary = {
                "oauth_ready": True,
                "country": "us",
                "checkin_available": True,
                "checkin_completed": True,
                "checkin_current": 1,
                "checkin_target": 1,
                "checkin_streak": 7,
                "read_to_earn_current": 30,
                "read_to_earn_max": 30,
            }

            # 1) API primary path with web=us & dapi=us
            web_data = _make_getuserinfo(market_token="ENUS", pc_max=150, country_attr="us")
            extras = {
                "accountName": "US User",
                "claimablePoints": 0,
                "streakDays": 20,
                "pageLang": "en-US",
                "hasChineseUi": False,
                "activities": {
                    "edgeBrowse": {"current": 30, "target": 30, "streak": 4},
                    "mobileApp": {"current": 0, "target": 1, "streak": 7},
                },
            }
            with (
                mock.patch.object(insp_mod, "fetch_getuserinfo_in_browser", return_value=web_data),
                mock.patch.object(insp_mod, "save_web_cookies_from_driver", return_value=0),
                mock.patch.object(insp, "_fetch_dapi_summary_best_effort", return_value=dapi_summary),
                mock.patch.object(insp, "_read_dashboard_web_extras", return_value=extras),
            ):
                api_snap = insp.fetch_full_snapshot(save_cache=False)

            self.assertTrue(api_snap.mobile_checkin.completed)
            self.assertEqual(api_snap.mobile_checkin.current, 1)
            self.assertFalse(api_snap.mobile_checkin.region_mismatch)
            self.assertEqual(api_snap.mobile_checkin.web_country, "us")
            self.assertEqual(api_snap.mobile_checkin.dapi_country, "us")
            self.assertTrue(api_snap.all_completed)

            # 2) DOM fallback path with web=us & dapi=us
            dash_data = {
                "accountName": "US User",
                "totalPoints": 2000,
                "streakDays": 20,
                "claimablePoints": 0,
                "pageLang": "en-US",
                "hasChineseUi": False,
                "dailySetCards": [
                    {
                        "title": "US Quiz",
                        "points": 10,
                        "completed": True,
                        "locked": False,
                        "url": "https://www.bing.com/search?q=1&filters=BTDSUOID:%22Gamification_DailySet_ENUS_20261206_Child1%22",
                    },
                ],
                "activities": {
                    "dailySet": {"current": 1, "target": 1, "streak": 20},
                    "edgeBrowse": {"current": 30, "target": 30, "streak": 4},
                    "mobileApp": {"current": 0, "target": 1, "streak": 7},
                },
            }
            earn_bundle = {
                "earn": {"earnDailyCards": [], "punchCards": [], "streakTiles": {}},
                "breakdown": {"current": 150, "max": 150, "raw": "PC search 150/150"},
            }
            with (
                mock.patch.object(insp_mod, "fetch_getuserinfo_in_browser", return_value=None),
                mock.patch.object(insp_mod, "save_web_cookies_from_driver", return_value=0),
                mock.patch.object(insp, "_parse_dashboard", return_value=dash_data),
                mock.patch.object(insp, "_parse_earn_page", return_value=earn_bundle),
                mock.patch.object(insp, "_fetch_dapi_summary_best_effort", return_value=dapi_summary),
            ):
                dom_snap = insp.fetch_full_snapshot(save_cache=False)

            self.assertTrue(dom_snap.mobile_checkin.completed)
            self.assertEqual(dom_snap.mobile_checkin.current, 1)
            self.assertFalse(dom_snap.mobile_checkin.region_mismatch)
            self.assertTrue(dom_snap.all_completed)

    def test_orchestrator_marks_geo_blocked_on_region_mismatch_and_daemon_skips_loop(self):
        from app.engine import orchestrator as orch_mod
        from app.engine.rewards_api import compute_missing_tasks
        from app.scheduler import daemon as daemon_mod

        with isolated_config_env():
            snap = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="big_acc",
                total_points=1334,
                streak_days=88,
                daily_set_current=3,
                daily_set_target=3,
                mobile_checkin=MobileCheckInStatus(
                    available=True,
                    current=0,
                    target=1,
                    streak_days=4,
                    completed=False,
                    oauth_ready=True,
                    dapi_completed=True,
                    dapi_country="us",
                    web_country="cn",
                    region_mismatch=True,
                ),
            )
            snap.search.current = 60
            snap.search.max_points = 60
            snap.search.source = "points_breakdown"
            snap.missing_tasks = compute_missing_tasks(snap)
            snap.all_completed = len(snap.missing_tasks) == 0

            st = orch_mod._save_account_status("big_acc", snap, increment_attempt=True, max_daily_attempts=2)
            self.assertTrue(st.get("mobile_geo_blocked"))
            self.assertFalse(st.get("completed"))
            self.assertEqual(len(st.get("missing_tasks") or []), 1)
            self.assertTrue(st["missing_tasks"][0].startswith("移动应用签到"))

            # Verify daemon._should_run_account_now skips futile retry when only cross-region mobile check-in remains
            sched_cfg = {"time": "00:00", "random_jitter_min": 0, "retry_interval_min": 10, "max_daily_attempts": 2}
            with mock.patch.object(daemon_mod.orchestrator, "is_account_logging_in", return_value=False):
                should_run = daemon_mod._should_run_account_now("big_acc", sched_cfg, force=False)
            self.assertFalse(should_run, "Daemon must not loop-retry when only cross-region mobile check-in is pending")

    def test_api_rewards_inspector_preserves_same_day_cross_region_zero_of_one(self):
        from app.engine import rewards_api

        with isolated_config_env():
            acc = {"id": "cn_us_zb", "name": "ZB", "email": "zb@qq.com", "profile_dir": "profiles/cn_us_zb"}
            prev = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="cn_us_zb",
                mobile_checkin=MobileCheckInStatus(
                    available=True,
                    current=0,
                    target=1,
                    streak_days=4,
                    completed=False,
                    oauth_ready=True,
                    dapi_completed=True,
                    dapi_country="us",
                    web_country="cn",
                    region_mismatch=True,
                ),
            )
            dapi_summary = {
                "oauth_ready": True,
                "country": "us",
                "checkin_available": True,
                "checkin_completed": True,
                "checkin_current": 1,
                "checkin_target": 1,
                "checkin_streak": 4,
                "read_to_earn_current": 0,
                "read_to_earn_max": 30,
            }
            with (
                mock.patch.object(rewards_api, "fetch_web_rewards_info", return_value=_make_getuserinfo("ZHCN", 60)),
                mock.patch("app.engine.mobile_checkin.fetch_dapi_summary", return_value=dapi_summary),
            ):
                snap = rewards_api.ApiRewardsInspector(acc).fetch_full_snapshot(prev_snapshot=prev, save_cache=False)

            self.assertIsNotNone(snap)
            self.assertFalse(snap.mobile_checkin.completed)
            self.assertEqual(snap.mobile_checkin.current, 0)
            self.assertTrue(snap.mobile_checkin.dapi_completed)
            self.assertTrue(snap.mobile_checkin.region_mismatch)
            self.assertEqual(snap.mobile_checkin.web_country, "cn")
            self.assertEqual(snap.mobile_checkin.dapi_country, "us")


class TestReadToEarnFixes(unittest.TestCase):
    def test_parse_dapi_me_summary_ignores_yesterday_progress_and_name_only_matches(self):
        from app.engine.mobile_checkin import _parse_dapi_me_summary

        yesterday_iso = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT05:00:00+00:00")
        today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")

        # Case 1: Yesterday's 30/30 + an unrelated card whose name (not offerid) contains readarticle
        me_stale = {
            "response": {
                "country": "us",
                "balance": 1334,
                "profile": {"attributes": {"country": "us"}},
                "promotions": [
                    {
                        "name": "ENUS_readarticle3_30points",
                        "attributes": {
                            "type": "readtoearn",
                            "offerid": "ENUS_readarticle3_30points",
                            "progress": "30",
                            "max": "30",
                            "complete": "True",
                            "last_updated": yesterday_iso,
                        },
                    },
                    {
                        "name": "legacy_readarticle_archive",
                        "attributes": {
                            "type": "other",
                            "offerid": "unrelated_offer_xyz",
                            "progress": "30",
                            "max": "30",
                            "complete": "True",
                            "last_updated": today_iso,
                        },
                    },
                ],
            }
        }
        summary = _parse_dapi_me_summary(me_stale, oauth_ready=True)
        self.assertTrue(summary["read_to_earn_available"])
        self.assertEqual(summary["read_to_earn_current"], 0)
        self.assertEqual(summary["read_to_earn_max"], 30)
        self.assertFalse(summary["read_to_earn_completed"])

        # Case 2: Today's genuine 30/30 is still reported as 30/30
        me_today = {
            "response": {
                "country": "us",
                "balance": 1364,
                "profile": {"attributes": {"country": "us"}},
                "promotions": [
                    {
                        "name": "ENUS_readarticle3_30points",
                        "attributes": {
                            "type": "readtoearn",
                            "offerid": "ENUS_readarticle3_30points",
                            "progress": "30",
                            "max": "30",
                            "complete": "True",
                            "last_updated": today_iso,
                        },
                    },
                ],
            }
        }
        summary_today = _parse_dapi_me_summary(me_today, oauth_ready=True)
        self.assertEqual(summary_today["read_to_earn_current"], 30)
        self.assertEqual(summary_today["read_to_earn_max"], 30)
        self.assertTrue(summary_today["read_to_earn_completed"])

    def test_first_article_p_zero_returns_checked_false_and_no_bogus_30_of_30(self):
        from app.engine import mobile_checkin, orchestrator as orch_mod, rewards_api

        with isolated_config_env():
            acc = {"id": "acc_p0", "name": "P0", "email": "p0@qq.com", "profile_dir": "profiles/acc_p0"}
            oauth_file = cfg_mod.get_mobile_oauth_file(acc["id"], cfg_mod.resolve_profile_dir(acc))
            rewards_api.write_encrypted_json(
                oauth_file,
                {"access_token": "tok_p0", "refresh_token": "ref_p0", "expires_at": int(time.time()) + 3600},
            )

            today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
            me_before = {
                "response": {
                    "country": "us",
                    "balance": 1324,
                    "profile": {"attributes": {"country": "us"}},
                    "promotions": [
                        {
                            "name": "Gamification_Sapphire_DailyCheckIn",
                            "attributes": {
                                "type": "checkin",
                                "offerid": "Gamification_Sapphire_DailyCheckIn",
                                "progress": "3",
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
            # Simulate server echoing 30/30 on post-run /dapi/me even though first article returned p=0
            me_after = {
                "response": {
                    "country": "us",
                    "balance": 1334,
                    "profile": {"attributes": {"country": "us"}},
                    "promotions": [
                        {
                            "name": "Gamification_Sapphire_DailyCheckIn",
                            "attributes": {
                                "type": "checkin",
                                "offerid": "Gamification_Sapphire_DailyCheckIn",
                                "progress": "4",
                                "complete": "True",
                                "last_updated": today_iso,
                            },
                        },
                        {
                            "name": "ENUS_readarticle3_30points",
                            "attributes": {
                                "type": "readtoearn",
                                "offerid": "ENUS_readarticle3_30points",
                                "progress": "30",
                                "max": "30",
                                "complete": "True",
                                "last_updated": today_iso,
                            },
                        },
                    ],
                }
            }

            get_calls = {"n": 0}

            class ZeroReadSession:
                def get(self, url, **kwargs):
                    get_calls["n"] += 1
                    return _FakeResp(200, me_before if get_calls["n"] == 1 else me_after)

                def post(self, url, json=None, **kwargs):
                    payload = json or {}
                    if payload.get("type") == 103:
                        return _FakeResp(200, {"response": {"activity": {"p": 0}}})
                    offerid = (payload.get("attributes") or {}).get("offerid", "")
                    if "readarticle" in offerid.lower():
                        return _FakeResp(200, {"response": {"activity": {"p": 0}}})
                    return _FakeResp(200, {"response": {"balance": 1334, "activity": {"p": 10}}})

                def close(self):
                    pass

            with (
                mock.patch.object(mobile_checkin, "create_http_session", return_value=ZeroReadSession()),
                mock.patch.object(mobile_checkin, "_interruptible_sleep", return_value=True),
            ):
                res = mobile_checkin.run_mobile_checkin(
                    driver=None, account=acc, read_delay_min=0.0, read_delay_max=0.0
                )

            self.assertTrue(res.get("completed"))
            self.assertEqual(res.get("dapi_country"), "us")
            self.assertEqual(res.get("heartbeat_p"), 0)
            self.assertFalse(res.get("read_to_earn_checked"), "Immediate p=0 must return read_to_earn_checked=False")
            self.assertEqual(res.get("read_to_earn_current"), 0, "Must NOT report bogus 30/30 after 0/30 + p=0 abort")
            self.assertEqual(res.get("read_to_earn_max"), 30)

            # Verify orchestrator does NOT lock mobile_read_checked_date when read_to_earn_checked is False
            extra_flags = {
                "mobile_attempted_date": datetime.now().strftime("%Y-%m-%d"),
                "mobile_geo_blocked": bool(res.get("geo_blocked")),
            }
            if res.get("read_to_earn_checked"):
                extra_flags["mobile_read_checked_date"] = datetime.now().strftime("%Y-%m-%d")
            saved = orch_mod._save_account_status(acc["id"], None, extra_flags=extra_flags)
            self.assertNotIn("mobile_read_checked_date", saved)


class TestAppJsCrossRegionRendering(unittest.TestCase):
    def test_app_js_renders_cross_region_unsynced_mobile_card(self):
        js_probe = r"""
const fs = require('fs');
const vm = require('vm');
const elements = {};
function makeEl(id) {
  return {
    id,
    textContent: '',
    innerHTML: '',
    title: '',
    value: '',
    disabled: false,
    checked: false,
    style: {},
    classList: { toggle() {} },
    appendChild() {},
    childNodes: [],
  };
}
const document = {
  hidden: false,
  activeElement: null,
  body: { getAttribute() { return 'light'; }, setAttribute() {} },
  getElementById(id) {
    if (!elements[id]) elements[id] = makeEl(id);
    return elements[id];
  },
  querySelectorAll() { return []; },
  createElement(tag) { return makeEl(tag); },
  addEventListener() {},
};
const sandbox = {
  window: { addEventListener() {} },
  document,
  console,
  setTimeout,
  clearTimeout,
};
vm.createContext(sandbox);
const src = fs.readFileSync('app/ui/web/app.js', 'utf8');
vm.runInContext(src, sandbox);
const todayIso = sandbox.localTodayIso();
sandbox.renderDashboard({
  active_account: { id: 'big', name: '波罗 迪亚', email: 'big@qq.com' },
  config: { schedule: { max_daily_attempts: 2 } },
  progress: { running: false },
  daily_status: { date: todayIso, completed: false, daily_attempts: 1, mobile_geo_blocked: true },
  snapshot: {
    timestamp: todayIso + ' 09:02:23',
    account_name: '波罗 迪亚',
    total_points: 1334,
    streak_days: 88,
    claimable_points: 0,
    daily_set_current: 3,
    daily_set_target: 3,
    earn_daily_points_current: 0,
    earn_daily_points_max: 0,
    search: { current: 60, max_points: 60 },
    edge_browse: { available: true, current_min: 30, target_min: 30, completed: true },
    mobile_checkin: {
      available: true,
      current: 0,
      target: 1,
      completed: false,
      oauth_ready: true,
      dapi_completed: true,
      dapi_country: 'us',
      web_country: 'cn',
      region_mismatch: true,
    },
    all_completed: false,
    missing_tasks: ['移动应用签到 (0/1 · US/CN跨区未同步)'],
  },
});
console.log(JSON.stringify({
  heroOverall: elements.heroOverall.textContent,
  heroMissingSummary: elements.heroMissingSummary.textContent,
  modulesHtml: elements.modulesGrid.innerHTML,
}));
"""
        proc = subprocess.run(
            ["node", "-e", js_probe],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            cwd=str(cfg_mod.APP_DIR),
        )
        self.assertEqual(proc.returncode, 0, f"node probe failed: {proc.stderr}")
        out = json.loads(proc.stdout.strip())
        self.assertEqual(out["heroOverall"], "待完成 1 项")
        self.assertIn("跨区未同步", out["heroMissingSummary"])
        self.assertIn("官网: 0/1 (DAPI us 已签，跨区未同步)", out["modulesHtml"])
        self.assertIn("待完成 · 跨区未同步", out["modulesHtml"])
        self.assertNotIn("签到: 1/1", out["modulesHtml"])


if __name__ == "__main__":
    unittest.main()
