# -*- coding: utf-8 -*-
"""Unit tests for v2.2.3 resilient HTTP session (OS IPv4 pre-resolution + requests.Session fallback):
1. curl_cffi raising curl: (28) Connection timed out transparently falls back to requests.Session,
   preserving headers (never python-requests UA), cookies (both directions), params/data/json/timeout/allow_redirects/proxies.
2. Normal curl_cffi 200 response never constructs or invokes fallback requests.Session.
3. _build_ipv4_resolve_entry() constructs host:port:ipv4 via socket.getaddrinfo(AF_INET) and
   _ResilientHttpSession injects/restores CurlOpt.RESOLVE cleanly.
4. mobile_checkin._exchange_refresh_token() succeeds via fallback when curl_cffi times out.
5. Non-transport errors are re-raised without triggering fallback.
"""

from __future__ import annotations

import socket
import unittest
from unittest import mock

import requests
from requests.cookies import RequestsCookieJar

from app.engine import mobile_checkin, rewards_api


class _DummyResponse:
    def __init__(self, status_code=200, payload=None, cookies=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"ok": True}
        self.text = str(self._payload)
        self.cookies = RequestsCookieJar()
        for k, v in (cookies or {}).items():
            self.cookies.set(k, v, domain=".bing.com", path="/")

    def json(self):
        return self._payload


class _FakePrimaryCurlSession:
    def __init__(self, exc=None, response=None, curl_options=None):
        self.headers = {"User-Agent": rewards_api.DEFAULT_EDGE_UA, "X-Custom": "abc"}
        self.cookies = RequestsCookieJar()
        self.curl_options = dict(curl_options or {})
        self.exc = exc
        self.response = response or _DummyResponse(200)
        self.calls = []
        self.observed_curl_options = []
        self.closed = False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, dict(kwargs)))
        self.observed_curl_options.append(dict(self.curl_options))
        if self.exc is not None:
            raise self.exc
        return self.response

    def close(self):
        self.closed = True


class _FakeFallbackRequestsSession:
    def __init__(self, response=None):
        self.headers = {"User-Agent": "python-requests/2.32.0"}
        self.cookies = RequestsCookieJar()
        self.response = response or _DummyResponse(200, {"fallback": True}, cookies={"resp_ck": "val1"})
        self.calls = []
        self.observed_headers_at_call = []
        self.observed_cookies_at_call = []
        self.closed = False

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, dict(kwargs)))
        self.observed_headers_at_call.append(dict(self.headers))
        self.observed_cookies_at_call.append({c.name: c.value for c in self.cookies})
        for c in self.response.cookies:
            self.cookies.set(c.name, c.value, domain=c.domain, path=c.path)
        return self.response

    def close(self):
        self.closed = True


class TestResilientHttpSessionV223(unittest.TestCase):
    def setUp(self):
        rewards_api.reset_http_fallback_state()

    def tearDown(self):
        rewards_api.reset_http_fallback_state()

    def test_fallback_on_curl_28_preserves_headers_cookies_body_and_writes_back_cookies(self):
        primary = _FakePrimaryCurlSession(
            exc=RuntimeError("Failed to perform, curl: (28) Connection timed out after 15001 milliseconds.")
        )
        primary.cookies.set("MUID", "muid_123", domain=".bing.com", path="/")

        created_fallbacks = []

        def make_fb():
            fb = _FakeFallbackRequestsSession(
                response=_DummyResponse(200, {"ok": "from_fallback"}, cookies={"SRCHHPGUSR": "updated"})
            )
            created_fallbacks.append(fb)
            return fb

        sess = rewards_api._ResilientHttpSession(
            primary,
            curl_resolve_opt="OPT_RESOLVE",
            fallback_factory=make_fb,
        )

        with (
            mock.patch.object(rewards_api, "_build_ipv4_resolve_entry", return_value="rewards.bing.com:443:150.171.28.10"),
            mock.patch.object(rewards_api.logger, "info") as m_info,
            mock.patch.object(rewards_api.logger, "warn") as m_warn,
        ):
            resp = sess.post(
                "https://rewards.bing.com/api/getuserinfo",
                params={"type": "1"},
                json={"a": 1},
                headers={"X-Req": "yes"},
                timeout=15,
                allow_redirects=False,
                proxies={"https": "http://127.0.0.1:8080"},
                impersonate="chrome",  # curl_cffi-only kwarg must be filtered out for requests
            )

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ok": "from_fallback"})
        self.assertEqual(len(created_fallbacks), 1)
        fb = created_fallbacks[0]
        self.assertEqual(len(fb.calls), 1)

        method, url, kw = fb.calls[0]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://rewards.bing.com/api/getuserinfo")
        self.assertEqual(kw["params"], {"type": "1"})
        self.assertEqual(kw["json"], {"a": 1})
        self.assertEqual(kw["headers"], {"X-Req": "yes"})
        self.assertEqual(kw["timeout"], 15)
        self.assertIs(kw["allow_redirects"], False)
        self.assertEqual(kw["proxies"], {"https": "http://127.0.0.1:8080"})
        self.assertNotIn("impersonate", kw)

        # Outbound headers & cookies copied cleanly (and never python-requests UA)
        self.assertEqual(fb.observed_headers_at_call[0].get("X-Custom"), "abc")
        self.assertNotIn("python-requests", fb.observed_headers_at_call[0].get("User-Agent", "").lower())
        self.assertEqual(fb.observed_cookies_at_call[0].get("MUID"), "muid_123")

        # Response cookies written back to primary session
        self.assertEqual(sess.cookies.get("SRCHHPGUSR"), "updated")
        # Single INFO notice on first sticky switch (no WARN spam)
        self.assertEqual(m_info.call_count, 1)
        self.assertEqual(m_warn.call_count, 0)
        self.assertTrue(rewards_api._FORCE_SYSTEM_DNS_FALLBACK)

        # Resolve option cleaned up after request
        self.assertNotIn("OPT_RESOLVE", primary.curl_options)

        sess.close()
        self.assertTrue(primary.closed)
        self.assertTrue(fb.closed)

    def test_normal_curl_cffi_200_never_triggers_fallback(self):
        primary = _FakePrimaryCurlSession(response=_DummyResponse(200, {"ok": "curl_cffi"}))
        fallback_factory = mock.MagicMock(side_effect=AssertionError("Fallback must NOT be created on HTTP 200"))
        sess = rewards_api._ResilientHttpSession(
            primary,
            curl_resolve_opt="OPT_RESOLVE",
            fallback_factory=fallback_factory,
        )

        with mock.patch.object(rewards_api, "_build_ipv4_resolve_entry", return_value="login.live.com:443:40.126.35.21"):
            resp = sess.get("https://login.live.com/oauth20_token.srf", timeout=10)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"ok": "curl_cffi"})
        fallback_factory.assert_not_called()
        # Verify Layer 1 injected host:port:ipv4 during call and cleaned up after
        self.assertEqual(primary.observed_curl_options[0].get("OPT_RESOLVE"), ["login.live.com:443:40.126.35.21"])
        self.assertNotIn("OPT_RESOLVE", primary.curl_options)

    def test_non_transport_exception_is_not_swallowed_by_fallback(self):
        primary = _FakePrimaryCurlSession(exc=ValueError("invalid caller arg"))
        fallback_factory = mock.MagicMock()
        sess = rewards_api._ResilientHttpSession(primary, fallback_factory=fallback_factory)
        with self.assertRaises(ValueError):
            sess.get("https://rewards.bing.com/api/getuserinfo")
        fallback_factory.assert_not_called()

    def test_build_ipv4_resolve_entry_formats_host_port_ip_and_handles_edge_cases(self):
        fake_infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("40.126.35.21", 443)),
        ]
        with mock.patch.object(rewards_api.socket, "getaddrinfo", return_value=fake_infos) as m_gai:
            entry = rewards_api._build_ipv4_resolve_entry("https://login.live.com/oauth20_token.srf")
        self.assertEqual(entry, "login.live.com:443:40.126.35.21")
        m_gai.assert_called_once_with("login.live.com", 443, socket.AF_INET, socket.SOCK_STREAM)

        # HTTP default port 80 and custom port
        fake_http = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("150.171.28.10", 8080))]
        with mock.patch.object(rewards_api.socket, "getaddrinfo", return_value=fake_http):
            self.assertEqual(
                rewards_api._build_ipv4_resolve_entry("http://example.com:8080/path"),
                "example.com:8080:150.171.28.10",
            )
            self.assertEqual(
                rewards_api._build_ipv4_resolve_entry("http://example.com/path"),
                "example.com:80:150.171.28.10",
            )

        # IP literals and gaierror return None cleanly
        self.assertIsNone(rewards_api._build_ipv4_resolve_entry("https://150.171.28.10/test"))
        with mock.patch.object(rewards_api.socket, "getaddrinfo", side_effect=socket.gaierror("dns failed")):
            self.assertIsNone(rewards_api._build_ipv4_resolve_entry("https://nonexistent.invalid/"))

    def test_create_http_session_wraps_curl_cffi_with_ipresolve_v4(self):
        sess = rewards_api.create_http_session(impersonate="chrome")
        try:
            self.assertIsInstance(sess, rewards_api._ResilientHttpSession)
            from curl_cffi import CurlOpt

            self.assertEqual(sess.curl_options.get(CurlOpt.IPRESOLVE), 1)
            self.assertEqual(sess.curl_options.get(CurlOpt.CONNECTTIMEOUT), rewards_api._CURL_CONNECT_TIMEOUT_SEC)
            self.assertNotIn("python-requests", sess.headers.get("User-Agent", "").lower())
        finally:
            sess.close()

    def test_sticky_circuit_breaker_bypasses_curl_cffi_on_same_and_new_sessions(self):
        primary = _FakePrimaryCurlSession(
            exc=RuntimeError("curl: (28) Connection timed out after 6001 milliseconds")
        )
        fb = _FakeFallbackRequestsSession(response=_DummyResponse(200, {"ok": True}))
        sess = rewards_api._ResilientHttpSession(
            primary,
            curl_resolve_opt="OPT_RESOLVE",
            fallback_factory=lambda: fb,
        )

        with (
            mock.patch.object(rewards_api, "_build_ipv4_resolve_entry", return_value="rewards.bing.com:443:150.171.28.10"),
            mock.patch.object(rewards_api.logger, "info") as m_info,
            mock.patch.object(rewards_api.logger, "warn") as m_warn,
        ):
            r1 = sess.get("https://rewards.bing.com/api/getuserinfo", timeout=15)
            r2 = sess.get("https://prod.rewardsplatform.microsoft.com/dapi/me", timeout=15)

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        # Primary curl_cffi called ONLY ONCE; second request bypassed curl_cffi completely!
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fb.calls), 2)
        self.assertEqual(m_info.call_count, 1, "Switch INFO log must fire only once per process")
        self.assertEqual(m_warn.call_count, 0)
        self.assertTrue(rewards_api._FORCE_SYSTEM_DNS_FALLBACK)

        # Subsequent create_http_session() in the same process returns plain requests.Session directly
        with mock.patch("curl_cffi.requests.Session", side_effect=AssertionError("Must NOT instantiate curl_cffi after trip")):
            new_sess = rewards_api.create_http_session(impersonate="chrome", headers={"X-Test": "1"})
        try:
            self.assertIsInstance(new_sess, requests.Session)
            self.assertNotIsInstance(new_sess, rewards_api._ResilientHttpSession)
            self.assertEqual(new_sess.headers.get("X-Test"), "1")
            self.assertNotIn("python-requests", new_sess.headers.get("User-Agent", "").lower())
        finally:
            new_sess.close()
            sess.close()

    def test_circuit_breaker_does_not_trip_when_fallback_also_fails(self):
        primary = _FakePrimaryCurlSession(exc=RuntimeError("curl: (28) Connection timed out"))

        class _FailingFallback:
            headers = {}
            cookies = RequestsCookieJar()

            def request(self, method, url, **kwargs):
                raise requests.exceptions.ConnectionError("offline")

            def close(self):
                pass

        sess = rewards_api._ResilientHttpSession(primary, fallback_factory=_FailingFallback)
        with (
            mock.patch.object(rewards_api.logger, "warn") as m_warn,
            self.assertRaises(requests.exceptions.ConnectionError),
        ):
            sess.get("https://rewards.bing.com/api/getuserinfo")

        self.assertFalse(rewards_api._FORCE_SYSTEM_DNS_FALLBACK)
        self.assertFalse(sess._use_fallback_directly)
        self.assertTrue(m_warn.called)

    def test_mobile_exchange_refresh_token_succeeds_via_fallback_on_curl_timeout(self):
        primary = _FakePrimaryCurlSession(
            exc=RuntimeError("curl: (28) Connection timed out after 20000 milliseconds")
        )
        fb = _FakeFallbackRequestsSession(
            response=_DummyResponse(
                200,
                {
                    "access_token": "fresh_tok_via_fallback",
                    "refresh_token": "fresh_ref_via_fallback",
                    "expires_in": 3600,
                },
            )
        )
        resilient = rewards_api._ResilientHttpSession(
            primary,
            curl_resolve_opt="OPT_RESOLVE",
            fallback_factory=lambda: fb,
        )
        dev_profile = {
            "model": "SM-S9210",
            "android_version": "14",
            "chrome_version": "134.0.6998.135",
            "app_id": mobile_checkin.MOBILE_APP_ID,
            "device_id": "dev-1234",
            "user_agent": "Mozilla/5.0 (Linux; Android 14; SM-S9210) BingSapphire/32.2.430730002",
        }
        resilient.headers.update(mobile_checkin._build_oauth_headers(dev_profile))

        with (
            mock.patch.object(mobile_checkin, "create_http_session", return_value=resilient),
            mock.patch.object(rewards_api, "_build_ipv4_resolve_entry", return_value="40.126.35.21"),
        ):
            tok_payload = mobile_checkin._exchange_refresh_token("old_refresh_tok", dev_profile)

        self.assertIsNotNone(tok_payload)
        self.assertEqual(tok_payload["access_token"], "fresh_tok_via_fallback")
        self.assertEqual(tok_payload["refresh_token"], "fresh_ref_via_fallback")
        self.assertEqual(len(fb.calls), 1)
        self.assertEqual(fb.calls[0][1], mobile_checkin.TOKEN_URL)
        self.assertIn("BingSapphire", fb.observed_headers_at_call[0].get("User-Agent", ""))
        self.assertNotIn("python-requests", fb.observed_headers_at_call[0].get("User-Agent", "").lower())


if __name__ == "__main__":
    unittest.main()
