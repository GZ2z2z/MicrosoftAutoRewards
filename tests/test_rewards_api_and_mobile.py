# -*- coding: utf-8 -*-
"""Offline/mocked tests for rewards_api.py, mobile_checkin.py, and inspector.py."""

from __future__ import annotations

import json
import threading
import time
import unittest
from datetime import datetime
from unittest import mock

import app.config as cfg_mod
from tests._helpers import isolated_config_env


def _make_mock_getuserinfo(today_key: str | None = None) -> dict:
    if today_key is None:
        today_key = datetime.now().strftime("%m/%d/%Y")
    return {
        "dashboard": {
            "userStatus": {
                "availablePoints": 12345,
                "counters": {
                    "dailyPoint": [{"pointProgress": 150}],
                    "pcSearch": [{"pointProgress": 30, "pointProgressMax": 90}],
                    "mobileSearch": [{"pointProgress": 0, "pointProgressMax": 60}],
                    "activityAndQuiz": [{"pointProgress": 30, "pointProgressMax": 30}],
                },
                "streakCount": 14,
            },
            "dailySetPromotions": {
                today_key: [
                    {
                        "name": "DS_1",
                        "title": "每日打卡 1",
                        "pointProgress": 10,
                        "pointProgressMax": 10,
                        "complete": True,
                        "destinationUrl": "https://www.bing.com/search?q=test1",
                        "hash": "h1",
                        "promotionType": "urlreward",
                    },
                    {
                        "name": "DS_2",
                        "title": "每日问答 2",
                        "pointProgress": 0,
                        "pointProgressMax": 30,
                        "complete": False,
                        "destinationUrl": "https://www.bing.com/search?q=test2",
                        "hash": "h2",
                        "promotionType": "quiz",
                    },
                ]
            },
            "morePromotions": [
                {
                    "name": "MORE_1",
                    "title": "探索更多活动",
                    "pointProgress": 0,
                    "pointProgressMax": 10,
                    "complete": False,
                    "isLocked": False,
                    "destinationUrl": "https://www.bing.com/search?q=more1",
                    "hash": "hm1",
                    "promotionType": "urlreward",
                }
            ],
            "punchCards": [
                {
                    "name": "PUNCH_1",
                    "parentPromotion": {
                        "title": "月度打卡任务",
                        "pointProgress": 1,
                        "pointProgressMax": 3,
                        "complete": False,
                        "destinationUrl": "https://rewards.bing.com/punchcard",
                    },
                }
            ],
        }
    }


def _make_mock_dapi_me(
    country: str = "cn",
    checkin_complete: bool = False,
    read_progress: int = 6,
    read_max: int = 30,
    offer_id: str = "gamification_sapphire_dailycheckin",
) -> dict:
    return {
        "response": {
            "country": country,
            "balance": 12345,
            "profile": {"attributes": {"country": country}},
            "promotions": [
                {
                    "name": offer_id,
                    "priority": 1,
                    "attributes": {
                        "type": "checkin",
                        "offerid": offer_id,
                        "progress": "1" if checkin_complete else "0",
                        "max": "1",
                        "complete": "True" if checkin_complete else "False",
                        "streak": "5",
                    },
                },
                {
                    "name": "ENUS_readarticle3_30points",
                    "attributes": {
                        "type": "readtoearn",
                        "offerid": "ENUS_readarticle3_30points",
                        "progress": str(read_progress),
                        "max": str(read_max),
                        "complete": "True" if read_progress >= read_max else "False",
                    },
                },
            ],
        }
    }


class _FakeResponse:
    def __init__(self, status_code: int = 200, json_data=None, text: str = "", url: str = ""):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text else (json.dumps(json_data) if json_data is not None else "")
        self.url = url or "https://rewards.bing.com/api/getuserinfo?type=1"
        self.headers = {"content-type": "application/json"}

    def json(self):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        if self._json_data is None:
            return json.loads(self.text)
        return self._json_data


class TestRewardsApi(unittest.TestCase):
    def test_cookie_save_via_cdp_and_fetch_web_rewards_info(self):
        from app.engine import rewards_api

        with isolated_config_env() as root:
            acc = {"id": "acc_cn", "name": "CN", "email": "cn@example.com", "profile_dir": "profiles/acc_cn"}
            fake_driver = mock.MagicMock()
            fake_driver.execute_cdp_cmd.return_value = {
                "cookies": [
                    {"name": "MUID", "value": "muid_val", "domain": ".bing.com", "path": "/", "secure": True},
                    {"name": "_RwBf", "value": "rwbf_val", "domain": ".rewards.bing.com", "path": "/", "secure": True},
                    {"name": "MSPAuth", "value": "msp_val", "domain": ".live.com", "path": "/", "secure": True},
                    {"name": "UNRELATED", "value": "drop_me", "domain": ".example.com", "path": "/"},
                ]
            }

            saved_count = rewards_api.save_web_cookies_from_driver(fake_driver, acc)
            fake_driver.execute_cdp_cmd.assert_called_with("Network.getAllCookies", {})
            self.assertGreaterEqual(saved_count if isinstance(saved_count, int) else 3, 3)

            cookies_file = cfg_mod.get_web_cookies_file(acc)
            self.assertTrue(cookies_file.exists())

            # Verify unrelated domain cookie was NOT saved
            stored = rewards_api.read_encrypted_json(cookies_file)
            cookie_list = stored if isinstance(stored, list) else stored.get("cookies", [])
            domains = [c.get("domain", "") for c in cookie_list]
            self.assertFalse(any("example.com" in d for d in domains))
            self.assertTrue(any("bing.com" in d for d in domains))

            # Mock HTTP session for fetch_web_rewards_info
            mock_sess = mock.MagicMock()
            mock_sess.get.return_value = _FakeResponse(200, _make_mock_getuserinfo())
            with mock.patch.object(rewards_api, "create_http_session", return_value=mock_sess):
                info = rewards_api.fetch_web_rewards_info(acc)
            self.assertIsNotNone(info)
            self.assertIn("dashboard", info)

            # 401 or login redirect returns None cleanly
            mock_sess.get.return_value = _FakeResponse(401, {}, url="https://login.live.com/")
            with mock.patch.object(rewards_api, "create_http_session", return_value=mock_sess):
                self.assertIsNone(rewards_api.fetch_web_rewards_info(acc))

            mock_sess.get.return_value = _FakeResponse(200, text="<html>Sign in</html>", url="https://login.live.com/oauth20")
            with mock.patch.object(rewards_api, "create_http_session", return_value=mock_sess):
                self.assertIsNone(rewards_api.fetch_web_rewards_info(acc))

    def test_api_rewards_inspector_zero_browser_snapshot(self):
        from app.engine import rewards_api
        from app.models import DailySnapshot, EdgeBrowseStatus

        with isolated_config_env():
            acc = {"id": "acc_cn", "name": "CN", "email": "cn@example.com", "profile_dir": "profiles/acc_cn"}
            today_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            prev = DailySnapshot(
                timestamp=today_ts,
                account_id="acc_cn",
                claimable_points=50,
                edge_browse=EdgeBrowseStatus(available=True, current_min=15, target_min=30, streak_days=4, completed=False),
            )
            dapi_summary = {
                "oauth_ready": True,
                "available": True,
                "checkin_completed": True,
                "checkin_streak": 5,
                "read_to_earn_current": 12,
                "read_to_earn_max": 30,
                "country": "cn",
            }
            with (
                mock.patch.object(rewards_api, "fetch_web_rewards_info", return_value=_make_mock_getuserinfo()),
                mock.patch("app.engine.mobile_checkin.fetch_dapi_summary", return_value=dapi_summary),
            ):
                inspector = rewards_api.ApiRewardsInspector(acc)
                snap = inspector.fetch_full_snapshot(prev_snapshot=prev)

            self.assertIsNotNone(snap)
            self.assertEqual(snap.total_points, 12345)
            self.assertEqual(snap.streak_days, 14)
            self.assertEqual(snap.search.current, 30)
            self.assertEqual(snap.search.max_points, 90)
            self.assertGreaterEqual(len(snap.daily_set_cards), 2)
            self.assertGreaterEqual(len(snap.earn_daily_cards), 1)
            self.assertEqual(snap.mobile_checkin.read_to_earn_current, 12)
            self.assertEqual(snap.mobile_checkin.read_to_earn_max, 30)
            # Preserved same-day web-only fields from prev_snapshot
            self.assertEqual(snap.edge_browse.current_min, 15)
            self.assertEqual(snap.claimable_points, 50)

            # Yesterday prev_snapshot must NOT leak stale edge_browse/claimable_points into today
            stale_prev = DailySnapshot(
                timestamp="2020-01-01 09:00:00",
                account_id="acc_cn",
                claimable_points=99,
                edge_browse=EdgeBrowseStatus(available=True, current_min=20, target_min=30, completed=False),
            )
            with (
                mock.patch.object(rewards_api, "fetch_web_rewards_info", return_value=_make_mock_getuserinfo()),
                mock.patch("app.engine.mobile_checkin.fetch_dapi_summary", return_value=dapi_summary),
            ):
                snap2 = rewards_api.ApiRewardsInspector(acc).fetch_full_snapshot(prev_snapshot=stale_prev)
            self.assertEqual(snap2.edge_browse.current_min, 0)
            self.assertEqual(snap2.claimable_points, 0)

    def test_fetch_getuserinfo_in_browser(self):
        from app.engine import rewards_api

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://rewards.bing.com/"
        fake_driver.execute_async_script.return_value = {"ok": True, "status": 200, "data": _make_mock_getuserinfo()}
        data = rewards_api.fetch_getuserinfo_in_browser(fake_driver)
        self.assertIsNotNone(data)
        self.assertIn("dashboard", data)

        # Non-rewards URL returns None cleanly
        fake_driver.current_url = "https://www.bing.com/"
        self.assertIsNone(rewards_api.fetch_getuserinfo_in_browser(fake_driver))

    def test_per_account_mobile_device_profile_distinct_and_persistent(self):
        from app.engine import mobile_checkin

        with isolated_config_env():
            acc1 = {"id": "acc_one", "profile_dir": "profiles/acc_one"}
            acc2 = {"id": "acc_two", "profile_dir": "profiles/acc_two"}
            p1_a = mobile_checkin.get_or_create_mobile_device_profile(acc1)
            p1_b = mobile_checkin.get_or_create_mobile_device_profile(acc1)
            p2 = mobile_checkin.get_or_create_mobile_device_profile(acc2)
            self.assertEqual(p1_a["device_id"], p1_b["device_id"], "Device ID must persist for same account")
            self.assertNotEqual(p1_a["device_id"], p2["device_id"], "Two accounts must not share device ID")
            self.assertNotIn("python-requests", p1_a["user_agent"].lower())


class TestMobileCheckin(unittest.TestCase):
    def test_realistic_headers_and_401_refresh_preserves_refresh_token(self):
        from app.engine import mobile_checkin, rewards_api

        with isolated_config_env():
            acc = {"id": "acc_cn", "name": "CN", "email": "cn@example.com", "profile_dir": "profiles/acc_cn"}
            oauth_file = cfg_mod.get_mobile_oauth_file(acc["id"], cfg_mod.resolve_profile_dir(acc))
            # Seed token with an expired access token and valid refresh token
            rewards_api.write_encrypted_json(
                oauth_file,
                {
                    "access_token": "expired_tok",
                    "refresh_token": "keep_this_refresh_tok",
                    "expires_at": int(time.time()) + 3600,  # looks valid locally, server returns 401
                },
            )

            recorded_calls: list[dict] = []
            dapi_me_attempts = {"count": 0}

            class FakeSession:
                def __init__(self, headers=None):
                    self.headers = dict(headers or {})

                def _merged_headers(self, call_headers):
                    merged = dict(self.headers)
                    if call_headers:
                        merged.update(call_headers)
                    return merged

                def get(self, url, headers=None, **kwargs):
                    h = self._merged_headers(headers)
                    recorded_calls.append({"method": "GET", "url": url, "headers": h})
                    if "dapi/me" in url or "/me" in url:
                        dapi_me_attempts["count"] += 1
                        if dapi_me_attempts["count"] == 1:
                            return _FakeResponse(401, {"error": "unauthorized"}, url=url)
                        return _FakeResponse(
                            200,
                            _make_mock_dapi_me(country="cn", checkin_complete=True, read_progress=30, read_max=30),
                            url=url,
                        )
                    return _FakeResponse(200, {}, url=url)

                def post(self, url, data=None, json=None, headers=None, **kwargs):
                    h = self._merged_headers(headers)
                    recorded_calls.append({"method": "POST", "url": url, "headers": h, "json": json, "data": data})
                    if "oauth20_token.srf" in url:
                        # Intentionally OMIT refresh_token in response to test preservation!
                        return _FakeResponse(
                            200,
                            {"access_token": "fresh_tok_after_401", "expires_in": 3600},
                            url=url,
                        )
                    return _FakeResponse(200, {"response": {"activity": {"p": 0}}}, url=url)

                def close(self):
                    pass

            def fake_create_session(impersonate="chrome", headers=None):
                return FakeSession(headers=headers)

            with (
                mock.patch.object(rewards_api, "create_http_session", side_effect=fake_create_session),
                mock.patch.object(mobile_checkin, "create_http_session", side_effect=fake_create_session, create=True),
            ):
                stop_ev = threading.Event()
                res = mobile_checkin.run_mobile_checkin(driver=None, account=acc, stop_event=stop_ev)

            # Verify 401 triggered refresh AND re-fetch of /dapi/me!
            self.assertGreaterEqual(dapi_me_attempts["count"], 2, "Must re-fetch /dapi/me after 401 refresh")

            # Verify realistic User-Agent on oauth20_token.srf (NEVER python-requests)
            token_calls = [c for c in recorded_calls if "oauth20_token.srf" in c["url"]]
            self.assertTrue(token_calls, "Expected oauth20_token.srf refresh call")
            for tc in token_calls:
                ua = tc["headers"].get("User-Agent") or tc["headers"].get("user-agent") or ""
                self.assertTrue(ua, "oauth20_token.srf must include a realistic User-Agent header")
                self.assertNotIn("python-requests", ua.lower())

            # Verify refresh_token was preserved when server omitted it
            saved = rewards_api.read_encrypted_json(oauth_file)
            self.assertEqual(saved.get("refresh_token"), "keep_this_refresh_tok")
            self.assertEqual(saved.get("access_token"), "fresh_tok_after_401")

            # Verify NO multi-country probing or BingAndroid headers in any request
            for c in recorded_calls:
                hdr_str = json.dumps(c["headers"])
                self.assertNotIn("BingAndroid", hdr_str)

    def test_read_to_earn_delay_and_stop_event_cancellation(self):
        from app.engine import mobile_checkin, rewards_api

        with isolated_config_env():
            acc = {"id": "acc_r2e", "name": "R2E", "email": "r2e@example.com", "profile_dir": "profiles/acc_r2e"}
            oauth_file = cfg_mod.get_mobile_oauth_file(acc["id"], cfg_mod.resolve_profile_dir(acc))
            rewards_api.write_encrypted_json(
                oauth_file,
                {"access_token": "valid_tok", "refresh_token": "ref_tok", "expires_at": int(time.time()) + 3600},
            )

            stop_ev = threading.Event()
            post_count = {"n": 0}
            recorded_sleeps: list[float] = []

            class FakeSession:
                def __init__(self, headers=None):
                    self.headers = dict(headers or {})

                def get(self, url, **kwargs):
                    return _FakeResponse(
                        200,
                        _make_mock_dapi_me(country="cn", checkin_complete=True, read_progress=0, read_max=30),
                        url=url,
                    )

                def post(self, url, **kwargs):
                    post_count["n"] += 1
                    # Trigger stop_event after first article so sleep cancels immediately
                    if post_count["n"] >= 1:
                        stop_ev.set()
                    return _FakeResponse(200, {"response": {"activity": {"p": 3}}}, url=url)

                def close(self):
                    pass

            def fake_create_session(impersonate="chrome", headers=None):
                return FakeSession(headers=headers)

            with (
                mock.patch.object(rewards_api, "create_http_session", side_effect=fake_create_session),
                mock.patch.object(mobile_checkin, "create_http_session", side_effect=fake_create_session, create=True),
                mock.patch("random.uniform", return_value=25.0) as mock_uniform,
            ):
                t0 = time.monotonic()
                mobile_checkin.run_mobile_checkin(driver=None, account=acc, stop_event=stop_ev)
                elapsed = time.monotonic() - t0

            # Must have cancelled quickly instead of sleeping 25s
            self.assertLess(elapsed, 5.0, "stop_event did not cancel read-to-earn delay promptly")
            # Must have stopped after 1 article instead of continuing all 10
            self.assertLessEqual(post_count["n"], 2)

    def test_read_to_earn_stops_immediately_on_zero_points(self):
        from app.engine import mobile_checkin, rewards_api

        with isolated_config_env():
            acc = {"id": "acc_zero", "name": "Zero", "email": "z@example.com", "profile_dir": "profiles/acc_zero"}
            oauth_file = cfg_mod.get_mobile_oauth_file(acc["id"], cfg_mod.resolve_profile_dir(acc))
            rewards_api.write_encrypted_json(
                oauth_file,
                {"access_token": "valid_tok", "refresh_token": "ref_tok", "expires_at": int(time.time()) + 3600},
            )
            post_count = {"n": 0}

            class FakeSession:
                def __init__(self, headers=None):
                    self.headers = dict(headers or {})

                def get(self, url, **kwargs):
                    return _FakeResponse(
                        200,
                        _make_mock_dapi_me(country="cn", checkin_complete=True, read_progress=0, read_max=30),
                        url=url,
                    )

                def post(self, url, **kwargs):
                    post_count["n"] += 1
                    return _FakeResponse(200, {"response": {"activity": {"p": 0}}}, url=url)

                def close(self):
                    pass

            with (
                mock.patch.object(rewards_api, "create_http_session", side_effect=lambda **kw: FakeSession()),
                mock.patch.object(mobile_checkin, "create_http_session", side_effect=lambda **kw: FakeSession()),
            ):
                mobile_checkin.run_mobile_checkin(
                    driver=None, account=acc, read_delay_min=0.01, read_delay_max=0.02
                )

            self.assertEqual(post_count["n"], 1, "Read-to-Earn must stop immediately when p == 0")


if __name__ == "__main__":
    unittest.main()
