# -*- coding: utf-8 -*-
"""Unit tests for v2.2.2 targeted SAAndroid type=103 cross-region heartbeat alignment:
1. _country_from_language_tag() extracts 2-letter region subtags strictly when present.
2. Initial run: dapi_country='us' + profile.attributes.language='zh-CN' + type=103(us)->p=0
   automatically sends ONE targeted SAAndroid type=103(cn)->p=5 and returns heartbeat_p=5.
3. already_done=True + force_heartbeat=True still runs type=103 (with aligned_country fallback),
   returning heartbeat_p=5 and skipped=False.
4. Healthy account (dapi_country='tw', type=103(tw)->p=10) sends ONLY 1 type=103 request.
5. orchestrator.inspect_account() discovering cross-region 0/1 automatically issues ONE
   fallback_country='cn', force_heartbeat=True call and refreshes snapshot to 1/1.
"""

from __future__ import annotations

import json
import time
import unittest
from datetime import datetime, timezone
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


class TestMobileType103AlignmentV222(unittest.TestCase):
    def test_country_from_language_tag(self):
        from app.engine.mobile_checkin import _country_from_language_tag

        self.assertEqual(_country_from_language_tag("zh-CN"), "cn")
        self.assertEqual(_country_from_language_tag("zh-TW"), "tw")
        self.assertEqual(_country_from_language_tag("en-US"), "us")
        self.assertEqual(_country_from_language_tag("zh_HK"), "hk")
        self.assertEqual(_country_from_language_tag("zh-Hans-CN"), "cn")
        self.assertEqual(_country_from_language_tag("en"), "")
        self.assertEqual(_country_from_language_tag("zh"), "")
        self.assertEqual(_country_from_language_tag("zh-hans"), "")
        self.assertEqual(_country_from_language_tag(""), "")
        self.assertEqual(_country_from_language_tag(None), "")

    def test_first_run_type103_us_p0_triggers_single_cn_alignment_from_profile_language(self):
        from app.engine import mobile_checkin, rewards_api

        with isolated_config_env():
            acc = {"id": "acc_big", "name": "Big", "email": "big@qq.com", "profile_dir": "profiles/acc_big"}
            oauth_file = cfg_mod.get_mobile_oauth_file(acc["id"], cfg_mod.resolve_profile_dir(acc))
            rewards_api.write_encrypted_json(
                oauth_file,
                {"access_token": "tok_big", "refresh_token": "ref_big", "expires_at": int(time.time()) + 3600},
            )

            today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
            me_before = {
                "response": {
                    "balance": 1611,
                    "profile": {"attributes": {"country": "us", "language": "zh-CN"}},
                    "promotions": [
                        {
                            "name": "Gamification_Sapphire_DailyCheckIn_Promotion",
                            "attributes": {
                                "type": "checkin",
                                "offerid": "Gamification_Sapphire_DailyCheckIn",
                                "progress": "3",
                                "complete": "False",
                            },
                        }
                    ],
                }
            }
            me_after = {
                "response": {
                    "balance": 1626,
                    "profile": {"attributes": {"country": "us", "language": "zh-CN"}},
                    "promotions": [
                        {
                            "name": "Gamification_Sapphire_DailyCheckIn_Promotion",
                            "attributes": {
                                "type": "checkin",
                                "offerid": "Gamification_Sapphire_DailyCheckIn",
                                "progress": "4",
                                "complete": "True",
                                "last_updated": today_iso,
                            },
                        }
                    ],
                }
            }

            type103_calls = []
            get_n = {"n": 0}

            class AlignSession:
                def get(self, url, **kwargs):
                    get_n["n"] += 1
                    return _FakeResp(200, me_before if get_n["n"] == 1 else me_after)

                def post(self, url, headers=None, json=None, **kwargs):
                    payload = json or {}
                    hdrs = headers or {}
                    if payload.get("type") == 103:
                        type103_calls.append(
                            {
                                "body_country": payload.get("country"),
                                "hdr_country": hdrs.get("X-Rewards-Country"),
                                "hdr_lang": hdrs.get("X-Rewards-Language"),
                                "hdr_appid": hdrs.get("X-Rewards-AppId"),
                                "hdr_devid": hdrs.get("X-Rewards-DeviceId"),
                            }
                        )
                        if payload.get("country") == "us":
                            return _FakeResp(200, {"response": {"balance": 1621, "activity": {"m": "us", "type": 103, "p": 0}}})
                        if payload.get("country") == "cn":
                            return _FakeResp(200, {"response": {"balance": 1626, "activity": {"m": "cn", "type": 103, "p": 5}}})
                    return _FakeResp(200, {"response": {"balance": 1621, "activity": {"m": "us", "type": 101, "p": 10}}})

                def close(self):
                    pass

            with (
                mock.patch.object(mobile_checkin, "create_http_session", return_value=AlignSession()),
                mock.patch.object(mobile_checkin, "_interruptible_sleep", return_value=True),
            ):
                res = mobile_checkin.run_mobile_checkin(
                    driver=None, account=acc, skip_read_to_earn=True, read_delay_min=0.0, read_delay_max=0.0
                )

            self.assertTrue(res.get("completed"))
            self.assertEqual(res.get("dapi_country"), "us")
            self.assertEqual(res.get("heartbeat_p"), 5)
            self.assertEqual(res.get("heartbeat_country"), "cn")
            self.assertEqual(len(type103_calls), 2, "Must send primary us then ONE aligned cn type=103")
            self.assertEqual(type103_calls[0]["body_country"], "us")
            self.assertEqual(type103_calls[1]["body_country"], "cn")
            self.assertEqual(type103_calls[1]["hdr_country"], "cn")
            self.assertEqual(type103_calls[1]["hdr_lang"], "zh-hans")
            self.assertEqual(type103_calls[0]["hdr_appid"], type103_calls[1]["hdr_appid"])
            self.assertEqual(type103_calls[0]["hdr_devid"], type103_calls[1]["hdr_devid"])

    def test_already_done_with_force_heartbeat_sends_aligned_type103_and_sets_skipped_false(self):
        from app.engine import mobile_checkin, rewards_api

        with isolated_config_env():
            acc = {"id": "acc_hb", "name": "HB", "email": "hb@qq.com", "profile_dir": "profiles/acc_hb"}
            oauth_file = cfg_mod.get_mobile_oauth_file(acc["id"], cfg_mod.resolve_profile_dir(acc))
            rewards_api.write_encrypted_json(
                oauth_file,
                {"access_token": "tok_hb", "refresh_token": "ref_hb", "expires_at": int(time.time()) + 3600},
            )

            today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
            me_done = {
                "response": {
                    "balance": 1621,
                    "profile": {"attributes": {"country": "us", "language": "zh-CN"}},
                    "promotions": [
                        {
                            "name": "Gamification_Sapphire_DailyCheckIn_Promotion",
                            "attributes": {
                                "type": "checkin",
                                "offerid": "Gamification_Sapphire_DailyCheckIn",
                                "progress": "4",
                                "complete": "True",
                                "last_updated": today_iso,
                            },
                        }
                    ],
                }
            }
            type103_countries = []
            type101_calls = {"n": 0}

            class ForceHbSession:
                def get(self, url, **kwargs):
                    return _FakeResp(200, me_done)

                def post(self, url, headers=None, json=None, **kwargs):
                    payload = json or {}
                    if payload.get("type") == 101:
                        type101_calls["n"] += 1
                    if payload.get("type") == 103:
                        c = payload.get("country")
                        type103_countries.append(c)
                        if c == "cn":
                            return _FakeResp(200, {"response": {"balance": 1626, "activity": {"m": "cn", "type": 103, "p": 5}}})
                        return _FakeResp(200, {"response": {"balance": 1621, "activity": {"m": "us", "type": 103, "p": 0}}})
                    return _FakeResp(200, {"response": {"activity": {"p": 0}}})

                def close(self):
                    pass

            with mock.patch.object(mobile_checkin, "create_http_session", return_value=ForceHbSession()):
                res = mobile_checkin.run_mobile_checkin(
                    driver=None,
                    account=acc,
                    skip_read_to_earn=True,
                    fallback_country="cn",
                    force_heartbeat=True,
                )

            self.assertEqual(type101_calls["n"], 0, "already_done must NOT re-post type=101")
            self.assertEqual(type103_countries, ["us", "cn"])
            self.assertEqual(res.get("heartbeat_p"), 5)
            self.assertEqual(res.get("heartbeat_country"), "cn")
            self.assertFalse(res.get("skipped"), "Successful forced heartbeat must set skipped=False")

    def test_same_region_healthy_account_does_not_send_second_type103(self):
        from app.engine import mobile_checkin, rewards_api

        with isolated_config_env():
            acc = {"id": "acc_tw", "name": "TW", "email": "tw@gmail.com", "profile_dir": "profiles/acc_tw"}
            oauth_file = cfg_mod.get_mobile_oauth_file(acc["id"], cfg_mod.resolve_profile_dir(acc))
            rewards_api.write_encrypted_json(
                oauth_file,
                {"access_token": "tok_tw", "refresh_token": "ref_tw", "expires_at": int(time.time()) + 3600},
            )

            today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S+00:00")
            me_before = {
                "response": {
                    "balance": 480,
                    "profile": {"attributes": {"country": "tw", "language": "zh-CN"}},
                    "promotions": [
                        {
                            "name": "Gamification_Sapphire_DailyCheckIn_Promotion",
                            "attributes": {
                                "type": "checkin",
                                "offerid": "Gamification_Sapphire_DailyCheckIn",
                                "progress": "3",
                                "complete": "False",
                            },
                        }
                    ],
                }
            }
            me_after = {
                "response": {
                    "balance": 500,
                    "profile": {"attributes": {"country": "tw", "language": "zh-CN"}},
                    "promotions": [
                        {
                            "name": "Gamification_Sapphire_DailyCheckIn_Promotion",
                            "attributes": {
                                "type": "checkin",
                                "offerid": "Gamification_Sapphire_DailyCheckIn",
                                "progress": "4",
                                "complete": "True",
                                "last_updated": today_iso,
                            },
                        }
                    ],
                }
            }

            type103_countries = []
            get_n = {"n": 0}

            class HealthyTwSession:
                def get(self, url, **kwargs):
                    get_n["n"] += 1
                    return _FakeResp(200, me_before if get_n["n"] == 1 else me_after)

                def post(self, url, headers=None, json=None, **kwargs):
                    payload = json or {}
                    if payload.get("type") == 103:
                        type103_countries.append(payload.get("country"))
                        return _FakeResp(200, {"response": {"balance": 500, "activity": {"m": "tw", "type": 103, "p": 10}}})
                    return _FakeResp(200, {"response": {"balance": 490, "activity": {"m": "tw", "type": 101, "p": 10}}})

                def close(self):
                    pass

            with (
                mock.patch.object(mobile_checkin, "create_http_session", return_value=HealthyTwSession()),
                mock.patch.object(mobile_checkin, "_interruptible_sleep", return_value=True),
            ):
                res = mobile_checkin.run_mobile_checkin(
                    driver=None, account=acc, skip_read_to_earn=True, fallback_country="cn"
                )

            self.assertEqual(type103_countries, ["tw"], "When primary type=103 succeeds (p=10), MUST NOT send a second type=103")
            self.assertEqual(res.get("heartbeat_p"), 10)
            self.assertEqual(res.get("heartbeat_country"), "tw")

    def test_orchestrator_inspect_account_auto_aligns_cross_region_zero_of_one(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {
                    "id": "big_qq",
                    "name": "波罗 迪亚",
                    "email": "big@qq.com",
                    "profile_dir": "profiles/big_qq",
                    "enabled": True,
                }
            ]
            cfg["active_account_id"] = "big_qq"
            cfg_mod.save_config(cfg)

            snap_before = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="big_qq",
                total_points=1621,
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
                all_completed=False,
                missing_tasks=["移动应用签到 (0/1 · US/CN跨区未同步)"],
            )
            snap_after = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="big_qq",
                total_points=1626,
                streak_days=88,
                daily_set_current=3,
                daily_set_target=3,
                mobile_checkin=MobileCheckInStatus(
                    available=True,
                    current=1,
                    target=1,
                    streak_days=4,
                    completed=True,
                    oauth_ready=True,
                    dapi_completed=True,
                    dapi_country="us",
                    web_country="cn",
                    region_mismatch=False,
                ),
                all_completed=True,
                missing_tasks=[],
            )

            fake_inspector = mock.MagicMock()
            fake_inspector.is_logged_in.return_value = True
            fake_inspector.fetch_full_snapshot.side_effect = [snap_before, snap_after]

            fake_driver = mock.MagicMock()
            orch = orch_mod.RewardsOrchestrator()

            with (
                mock.patch.object(orch_mod, "create_driver", return_value=fake_driver),
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_inspector),
                mock.patch.object(orch_mod, "save_web_cookies_from_driver", return_value=0),
                mock.patch.object(orch_mod, "release_profile_locks"),
                mock.patch.object(orch, "_cleanup_driver"),
                mock.patch.object(
                    orch_mod,
                    "run_mobile_checkin",
                    return_value={
                        "available": True,
                        "completed": True,
                        "skipped": False,
                        "dapi_country": "us",
                        "heartbeat_p": 5,
                        "heartbeat_country": "cn",
                    },
                ) as m_mob,
            ):
                out = orch.inspect_account("big_qq")

            m_mob.assert_called_once()
            call_kw = m_mob.call_args.kwargs
            self.assertEqual(call_kw.get("fallback_country"), "cn")
            self.assertTrue(call_kw.get("force_heartbeat"))
            self.assertTrue(call_kw.get("skip_read_to_earn"))
            self.assertEqual(fake_inspector.fetch_full_snapshot.call_count, 2)
            self.assertEqual(out["total_points"], 1626)
            self.assertTrue(out["mobile_checkin"]["completed"])
            self.assertEqual(out["mobile_checkin"]["current"], 1)
            self.assertTrue(out["all_completed"])

            st = orch_mod.load_account_status("big_qq")
            self.assertTrue(st.get("completed"))
            self.assertFalse(st.get("mobile_geo_blocked"))

    def test_orchestrator_inspect_account_skips_alignment_when_dapi_not_completed_or_task_disabled(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {
                    "id": "ro_acc",
                    "name": "RO",
                    "email": "ro@qq.com",
                    "profile_dir": "profiles/ro_acc",
                    "enabled": True,
                }
            ]
            cfg["active_account_id"] = "ro_acc"
            cfg["tasks"]["mobile_checkin"] = True
            cfg_mod.save_config(cfg)

            # Case 1: dapi_completed=False (morning before check-in) -> inspect_account must stay read-only!
            snap_unchecked = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="ro_acc",
                total_points=1600,
                streak_days=88,
                mobile_checkin=MobileCheckInStatus(
                    available=True,
                    current=0,
                    target=1,
                    completed=False,
                    oauth_ready=True,
                    dapi_completed=False,
                    dapi_country="us",
                    web_country="cn",
                    region_mismatch=True,
                ),
            )
            fake_inspector = mock.MagicMock()
            fake_inspector.is_logged_in.return_value = True
            fake_inspector.fetch_full_snapshot.return_value = snap_unchecked
            orch = orch_mod.RewardsOrchestrator()

            with (
                mock.patch.object(orch_mod, "create_driver", return_value=mock.MagicMock()),
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_inspector),
                mock.patch.object(orch_mod, "save_web_cookies_from_driver", return_value=0),
                mock.patch.object(orch_mod, "release_profile_locks"),
                mock.patch.object(orch, "_cleanup_driver"),
                mock.patch.object(orch_mod, "run_mobile_checkin") as m_mob,
            ):
                orch.inspect_account("ro_acc")
            m_mob.assert_not_called()

            # Case 2: dapi_completed=True, but tasks.mobile_checkin=False -> must NOT call run_mobile_checkin!
            cfg["tasks"]["mobile_checkin"] = False
            cfg_mod.save_config(cfg)
            snap_checked = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="ro_acc",
                total_points=1610,
                streak_days=88,
                mobile_checkin=MobileCheckInStatus(
                    available=True,
                    current=0,
                    target=1,
                    completed=False,
                    oauth_ready=True,
                    dapi_completed=True,
                    dapi_country="us",
                    web_country="cn",
                    region_mismatch=True,
                ),
            )
            fake_inspector.fetch_full_snapshot.return_value = snap_checked
            with (
                mock.patch.object(orch_mod, "create_driver", return_value=mock.MagicMock()),
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_inspector),
                mock.patch.object(orch_mod, "save_web_cookies_from_driver", return_value=0),
                mock.patch.object(orch_mod, "release_profile_locks"),
                mock.patch.object(orch, "_cleanup_driver"),
                mock.patch.object(orch_mod, "run_mobile_checkin") as m_mob2,
            ):
                orch.inspect_account("ro_acc")
            m_mob2.assert_not_called()

    def test_run_pipeline_does_not_repeat_type103_when_phase0_already_attempted_cn_with_p0(self):
        from app.engine import orchestrator as orch_mod

        with isolated_config_env():
            cfg = cfg_mod.load_config()
            cfg["accounts"] = [
                {
                    "id": "p0_dup",
                    "name": "NoDup",
                    "email": "nodup@qq.com",
                    "profile_dir": "profiles/p0_dup",
                    "enabled": True,
                }
            ]
            cfg["active_account_id"] = "p0_dup"
            cfg["tasks"] = {
                "daily_set": True,
                "earn_tasks": False,
                "mobile_checkin": True,
                "edge_browse": False,
                "bing_search": False,
                "auto_claim": False,
            }
            cfg_mod.save_config(cfg)

            snap_mismatch = DailySnapshot(
                timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                account_id="p0_dup",
                total_points=1621,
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
                all_completed=False,
                missing_tasks=["移动应用签到 (0/1 · US/CN跨区未同步)"],
            )

            fake_inspector = mock.MagicMock()
            fake_inspector.is_logged_in.return_value = True
            fake_inspector.fetch_full_snapshot.return_value = snap_mismatch
            orch = orch_mod.RewardsOrchestrator()

            with (
                mock.patch.object(orch_mod, "create_driver", return_value=mock.MagicMock()),
                mock.patch.object(orch_mod, "RewardsInspector", return_value=fake_inspector),
                mock.patch.object(orch_mod, "fetch_web_rewards_info", return_value=None),
                mock.patch.object(orch_mod, "save_web_cookies_from_driver", return_value=0),
                mock.patch.object(orch_mod, "release_profile_locks"),
                mock.patch.object(orch, "_cleanup_driver"),
                mock.patch.object(orch, "_interruptible_sleep", return_value=False),
                mock.patch.object(
                    orch_mod,
                    "run_mobile_checkin",
                    return_value={
                        "available": True,
                        "completed": True,
                        "skipped": False,
                        "dapi_country": "us",
                        "heartbeat_p": 0,
                        "heartbeat_country": "us",
                        "attempted_heartbeat_countries": ["us", "cn"],
                        "read_to_earn_checked": True,
                    },
                ) as m_mob,
            ):
                orch.run_pipeline(account_id="p0_dup", silent=True)

            self.assertEqual(
                m_mob.call_count,
                1,
                "When Phase 0 already attempted type=103 for 'cn' (even with p=0), pre_snap must NOT repeat it",
            )


if __name__ == "__main__":
    unittest.main()
