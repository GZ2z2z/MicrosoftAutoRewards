# -*- coding: utf-8 -*-
"""
Mobile App Check-in (移动应用 签到: 1/1) automation via Microsoft Rewards DAPI.
Bootstraps OAuth2 token seamlessly from the logged-in Edge session and refreshes
automatically on subsequent days without needing a phone.
"""

from __future__ import annotations

import json
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import requests

from app.config import get_mobile_oauth_file, resolve_profile_dir
from app.engine.inspector import DASHBOARD_URL, RewardsInspector
from app.logger import logger

CLIENT_ID = "0000000040170455"
SCOPE = "service::prod.rewardsplatform.microsoft.com::MBI_SSL"
REDIRECT_URI = "https://login.live.com/oauth20_desktop.srf"
AUTH_URL = "https://login.live.com/oauth20_authorize.srf"
TOKEN_URL = "https://login.live.com/oauth20_token.srf"
DAPI_ME = "https://prod.rewardsplatform.microsoft.com/dapi/me"
DAPI_ACTIVITIES = "https://prod.rewardsplatform.microsoft.com/dapi/me/activities"

MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/133.0.0.0 Mobile Safari/537.36 BingSapphire/32.2.430730002"
)
MOBILE_APP_ID = "SAAndroid/32.2.430730002"


def _load_token_cache(token_path: Path) -> Dict[str, Any]:
    if not token_path.exists():
        return {}
    try:
        data = json.loads(token_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_token_cache(token_path: Path, data: Dict[str, Any]):
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _exchange_refresh_token(refresh_token: str) -> Optional[Dict[str, Any]]:
    try:
        resp = requests.post(
            TOKEN_URL,
            data={
                "client_id": CLIENT_ID,
                "refresh_token": refresh_token,
                "scope": SCOPE,
                "grant_type": "refresh_token",
                "redirect_uri": REDIRECT_URI,
            },
            timeout=20,
        )
        if resp.status_code == 200:
            payload = resp.json()
            if payload.get("access_token"):
                payload["expires_at"] = time.time() + int(payload.get("expires_in", 3600))
                return payload
        logger.warn(f"Refresh token 刷新返回状态 {resp.status_code}", "mobile")
    except Exception as e:
        logger.warn(f"Refresh token 刷新失败: {e}", "mobile")
    return None


def _bootstrap_oauth_via_driver(driver) -> Optional[Dict[str, Any]]:
    """
    Use the authenticated Edge WebDriver session to obtain OAuth authorization code
    and exchange for access_token + refresh_token.
    """
    logger.info("首次初始化移动应用 OAuth 凭据，正在从当前 Edge 登录态获取授权...", "mobile")
    params = urllib.parse.urlencode(
        {
            "client_id": CLIENT_ID,
            "response_type": "code",
            "scope": SCOPE,
            "redirect_uri": REDIRECT_URI,
        }
    )
    url = f"{AUTH_URL}?{params}"
    main_win = driver.current_window_handle
    before = set(driver.window_handles)
    driver.execute_script("window.open(arguments[0], '_blank');", url)
    time.sleep(2.0)
    new_ws = set(driver.window_handles) - before
    if new_ws:
        driver.switch_to.window(list(new_ws)[0])

    code = None
    try:
        end = time.time() + 30
        while time.time() < end:
            cur = driver.current_url or ""
            if cur.startswith(REDIRECT_URI) or "code=" in cur:
                parsed = urllib.parse.urlparse(cur)
                qs = urllib.parse.parse_qs(parsed.query)
                if "code" in qs and qs["code"]:
                    code = qs["code"][0]
                    break
            # Auto-click consent "Yes/Accept/继续/是" button if Microsoft asks permission
            try:
                driver.execute_script(
                    """
                    const btn = document.getElementById('idSIButton9') ||
                                document.getElementById('acceptButton') ||
                                Array.from(document.querySelectorAll('button, input[type="submit"]')).find(b =>
                                    /^(Accept|Yes|Continue|同意|接受|是|继续)$/i.test((b.innerText || b.value || '').trim())
                                );
                    if (btn) btn.click();
                    """
                )
            except Exception:
                pass
            time.sleep(1.0)
    finally:
        if new_ws:
            try:
                driver.close()
            except Exception:
                pass
        try:
            driver.switch_to.window(main_win)
        except Exception:
            if driver.window_handles:
                driver.switch_to.window(driver.window_handles[0])

    if not code:
        logger.warn("未能自动提取移动应用 OAuth 授权码 (可能需要手动同意授权)。", "mobile")
        return None

    try:
        resp = requests.post(
            TOKEN_URL,
            data={
                "client_id": CLIENT_ID,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": REDIRECT_URI,
            },
            timeout=20,
        )
        if resp.status_code == 200:
            payload = resp.json()
            if payload.get("access_token"):
                payload["expires_at"] = time.time() + int(payload.get("expires_in", 3600))
                logger.success("移动应用 OAuth 凭据初始化成功！", "mobile")
                return payload
        logger.warn(f"OAuth token 交换失败 ({resp.status_code}): {resp.text[:200]}", "mobile")
    except Exception as e:
        logger.warn(f"OAuth token 交换异常: {e}", "mobile")
    return None


def ensure_access_token(driver, account: Dict[str, Any]) -> Optional[str]:
    acc_id = account.get("id", "default")
    prof_dir = resolve_profile_dir(account) if account else None
    token_path = get_mobile_oauth_file(acc_id, prof_dir)
    cache = _load_token_cache(token_path)

    if cache.get("access_token") and time.time() < float(cache.get("expires_at", 0)) - 300:
        return cache["access_token"]

    if cache.get("refresh_token"):
        refreshed = _exchange_refresh_token(cache["refresh_token"])
        if refreshed:
            _save_token_cache(token_path, refreshed)
            return refreshed["access_token"]

    if driver is not None:
        fresh = _bootstrap_oauth_via_driver(driver)
        if fresh:
            _save_token_cache(token_path, fresh)
            return fresh["access_token"]

    return None


def _build_mobile_headers(access_token: str, country: str = "cn") -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=UTF-8",
        "User-Agent": MOBILE_UA,
        "X-Rewards-AppId": MOBILE_APP_ID,
        "X-Rewards-PartnerId": "startapp",
        "X-Rewards-IsMobile": "true",
        "X-Rewards-Country": country.lower(),
        "X-Rewards-Language": "zh-hans",
    }


def _fetch_dapi_me(access_token: str) -> Dict[str, Any]:
    headers = _build_mobile_headers(access_token, "cn")
    resp = requests.get(
        DAPI_ME,
        params={"channel": "SAAndroid", "options": "613"},
        headers=headers,
        timeout=20,
    )
    if resp.status_code == 200:
        return resp.json()
    logger.warn(f"DAPI /me 请求返回 {resp.status_code}: {resp.text[:200]}", "mobile")
    return {}


def _run_read_to_earn_http(resp_obj: Dict[str, Any], headers: Dict[str, str], country: str, stop_event=None) -> bool:
    """Execute Read-to-Earn promotions via lightweight pure HTTP requests."""
    checked = True
    try:
        promos = resp_obj.get("promotions") or []
        for p in promos:
            attrs = p.get("attributes") or {}
            offer_id = attrs.get("offerid", "")
            if "readarticle" in offer_id.lower() and str(attrs.get("complete", "")).lower() != "true":
                logger.info(f"检测到移动阅读赚积分任务 ({offer_id})，尝试自动完成...", "mobile")
                for _ in range(10):
                    if stop_event and stop_event.is_set():
                        break
                    r_art = requests.post(
                        DAPI_ACTIVITIES,
                        headers=headers,
                        json={
                            "amount": 1,
                            "country": country,
                            "id": str(uuid.uuid4()),
                            "type": 101,
                            "attributes": {"offerid": offer_id},
                        },
                        timeout=15,
                    )
                    if r_art.status_code not in (200, 201):
                        break
                    try:
                        act_p = ((r_art.json().get("response") or {}).get("activity") or {}).get("p", 0)
                        if not act_p:
                            break
                    except Exception:
                        pass
                    time.sleep(0.8)
    except Exception:
        checked = False
    return checked


def run_mobile_checkin(
    driver,
    inspector: RewardsInspector,
    account: Dict[str, Any],
    stop_event=None,
    pre_tile: Optional[Dict[str, Any]] = None,
    skip_read_to_earn: bool = False,
) -> Dict[str, Any]:
    """
    Check dashboard status for 移动应用 (签到: 0/1 -> 1/1).
    If incomplete, execute mobile check-in via Microsoft Rewards DAPI and verify on /dashboard.
    """
    logger.info("正在检查【移动应用每日签到】状态...", "mobile")
    if pre_tile is not None:
        mob_tile = pre_tile if pre_tile.get("target") else None
    else:
        dash = inspector._parse_dashboard()
        mob_tile = (dash.get("activities") or {}).get("mobileApp")

    if mob_tile and mob_tile["current"] >= mob_tile["target"]:
        if skip_read_to_earn:
            logger.success(
                f"今日移动应用签到与阅读任务已完成 ({mob_tile['current']}/{mob_tile['target']})，跳过。",
                "mobile",
            )
            return {
                "available": True,
                "completed": True,
                "skipped": True,
                "read_to_earn_checked": False,
                "current": mob_tile["current"],
                "target": mob_tile["target"],
            }
        # Only run lightweight HTTP Read-to-Earn check without re-posting check-in or reloading /dashboard
        read_checked = False
        token = ensure_access_token(driver, account)
        if token:
            me_data = _fetch_dapi_me(token)
            resp_obj = me_data.get("response") or me_data
            profile = resp_obj.get("profile") or {}
            country = (profile.get("attributes") or {}).get("country") or resp_obj.get("country") or "cn"
            read_checked = _run_read_to_earn_http(resp_obj, _build_mobile_headers(token, country), country, stop_event)
        logger.success(
            f"今日移动应用签到已完成 ({mob_tile['current']}/{mob_tile['target']})，已跳过重复签到。",
            "mobile",
        )
        return {
            "available": True,
            "completed": True,
            "skipped": True,
            "read_to_earn_checked": read_checked,
            "current": mob_tile["current"],
            "target": mob_tile["target"],
        }

    if not mob_tile:
        logger.info("当前账号仪表盘未展示【移动应用】打卡卡片，尝试查询 DAPI 状态...", "mobile")

    token = ensure_access_token(driver, account)
    if not token:
        logger.warn("未获取到移动应用 OAuth Token，本次无法执行移动应用自动签到。", "mobile")
        return {"available": bool(mob_tile), "completed": False, "read_to_earn_checked": False, "error": "no_oauth_token"}

    me_data = _fetch_dapi_me(token)
    resp_obj = me_data.get("response") or me_data
    profile = resp_obj.get("profile") or {}
    country = (
        (profile.get("attributes") or {}).get("country")
        or resp_obj.get("country")
        or "cn"
    )
    # Detect local timezone offset as (+/-)HH:MM:SS for Gamification_Sapphire_DailyCheckIn
    local_offset = datetime.now().astimezone().utcoffset()
    offset_sec = int(local_offset.total_seconds()) if local_offset else 0
    sign = "-" if offset_sec < 0 else ""
    abs_sec = abs(offset_sec)
    oh, rem = divmod(abs_sec, 3600)
    om, os_ = divmod(rem, 60)
    tz_offset_str = f"{sign}{oh:02d}:{om:02d}:{os_:02d}"
    today_ymd = datetime.now().strftime("%Y%m%d")

    # Find dynamic check-in offerid from /dapi/me promotions (default Gamification_Sapphire_DailyCheckIn)
    checkin_offerid = "Gamification_Sapphire_DailyCheckIn"
    promos = resp_obj.get("promotions") or []
    for p in promos:
        attrs = p.get("attributes") or {}
        if attrs.get("type") == "checkin" and attrs.get("offerid"):
            checkin_offerid = attrs["offerid"]
            break

    logger.info(f"DAPI 账户区域: {country}，正在提交移动应用每日签到 ({checkin_offerid})...", "mobile")

    payload_101 = {
        "id": str(uuid.uuid4()),
        "type": 101,
        "amount": 1,
        "country": country,
        "attributes": {
            "offerid": checkin_offerid,
            "date": today_ymd,
            "signIn": False,
            "timezoneOffset": tz_offset_str,
        },
    }
    headers = _build_mobile_headers(token, country)

    checkin_ok = False
    try:
        r = requests.post(DAPI_ACTIVITIES, headers=headers, json=payload_101, timeout=20)
        logger.info(f"DAPI 签到响应 [{r.status_code}]: {r.text[:240]}", "mobile")
        if r.status_code == 401:
            acc_id = account.get("id", "default")
            token_path = get_mobile_oauth_file(acc_id, resolve_profile_dir(account))
            token_path.unlink(missing_ok=True)
            token = ensure_access_token(driver, account)
            if token:
                headers = _build_mobile_headers(token, country)
                r = requests.post(DAPI_ACTIVITIES, headers=headers, json=payload_101, timeout=20)
                logger.info(f"重试 DAPI 签到响应 [{r.status_code}]: {r.text[:240]}", "mobile")

        if r.status_code in (200, 201):
            checkin_ok = True
            # Also send type=103 streak heartbeat in case account uses both
            try:
                utc_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                requests.post(
                    DAPI_ACTIVITIES,
                    headers=headers,
                    json={
                        "id": str(uuid.uuid4()),
                        "timestamp": utc_ts,
                        "type": 103,
                        "amount": 1,
                        "country": country,
                        "retry_in_background": True,
                    },
                    timeout=15,
                )
            except Exception:
                pass
    except Exception as e:
        logger.warn(f"DAPI 签到请求异常: {e}", "mobile")

    # Also check if Read-to-Earn promotions exist in /dapi/me (up to 10 articles / 30 pts)
    read_checked = True
    if not skip_read_to_earn:
        read_checked = _run_read_to_earn_http(resp_obj, headers, country, stop_event)

    # Check DAPI Gamification_Sapphire_DailyCheckIn_Promotion status
    sapphire_done_today = False
    try:
        after_me = _fetch_dapi_me(token)
        after_resp = after_me.get("response") or after_me
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for p in (after_resp.get("promotions") or []):
            if "DailyCheckIn" in p.get("name", ""):
                lu = str((p.get("attributes") or {}).get("last_updated", ""))
                if lu.startswith(today_prefix):
                    sapphire_done_today = True
                    logger.info(
                        f"DAPI 移动签到记录已更新 (progress={(p.get('attributes') or {}).get('progress')}, last_updated={lu[:19]})",
                        "mobile",
                    )
    except Exception:
        pass

    # Verify on real /dashboard UI
    time.sleep(2.5)
    driver.get(DASHBOARD_URL)
    time.sleep(3.5)
    verify_dash = inspector._parse_dashboard()
    verify_tile = (verify_dash.get("activities") or {}).get("mobileApp")

    if verify_tile:
        is_done = verify_tile["current"] >= verify_tile["target"]
        if is_done:
            logger.success(
                f"移动应用每日签到核验成功: {verify_tile['current']}/{verify_tile['target']}！",
                "mobile",
            )
        else:
            logger.warn(
                f"移动应用 DAPI 签到已触发 (sapphire_done={sapphire_done_today})，但仪表盘卡片仍显示 {verify_tile['current']}/{verify_tile['target']}。",
                "mobile",
            )
        return {
            "available": True,
            "completed": is_done,
            "current": verify_tile["current"],
            "target": verify_tile["target"],
            "api_ok": checkin_ok,
            "sapphire_done": sapphire_done_today,
            "read_to_earn_checked": read_checked,
        }

    return {
        "available": False,
        "completed": checkin_ok,
        "api_ok": checkin_ok,
        "sapphire_done": sapphire_done_today,
        "read_to_earn_checked": read_checked,
    }
