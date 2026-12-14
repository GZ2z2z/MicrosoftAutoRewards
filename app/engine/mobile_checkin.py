# -*- coding: utf-8 -*-
"""
Mobile App Check-in & Read-to-Earn automation via Microsoft Rewards DAPI.
100% browser-free whenever OAuth token is cached/refreshable; single authoritative
country/app identity per account to prevent Microsoft Rewards risk-control triggers.
"""

from __future__ import annotations

import random
import re
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.config import (
    atomic_write_json,
    get_mobile_device_file,
    get_mobile_oauth_file,
    load_config,
    resolve_profile_dir,
)
from app.engine.rewards_api import (
    create_http_session,
    read_encrypted_json,
    write_encrypted_json,
)
from app.logger import logger

CLIENT_ID = "0000000040170455"
SCOPE = "service::prod.rewardsplatform.microsoft.com::MBI_SSL"
REDIRECT_URI = "https://login.live.com/oauth20_desktop.srf"
AUTH_URL = "https://login.live.com/oauth20_authorize.srf"
TOKEN_URL = "https://login.live.com/oauth20_token.srf"
DAPI_ME = "https://prod.rewardsplatform.microsoft.com/dapi/me"
DAPI_ACTIVITIES = "https://prod.rewardsplatform.microsoft.com/dapi/me/activities"

MOBILE_APP_ID = "SAAndroid/32.2.430730002"
MOBILE_PARTNER_ID = "startapp"

_DEVICE_TEMPLATES: List[Tuple[str, str, str]] = [
    ("23127PN0CC", "14", "134.0.6998.135"),   # Xiaomi 14
    ("2210132C", "14", "133.0.6943.137"),     # Xiaomi 13 Pro
    ("PHZ110", "14", "134.0.6998.108"),       # OPPO Find X7
    ("V2309A", "14", "133.0.6943.121"),       # vivo X100
    ("PJD110", "14", "134.0.6998.135"),       # OnePlus 12
    ("BVL-AN00", "14", "133.0.6943.137"),     # HONOR Magic6
    ("SM-S9110", "14", "134.0.6998.108"),     # Samsung S23 CN
    ("SM-S9210", "14", "134.0.6998.135"),     # Samsung S24 CN
    ("2311DRK48C", "14", "133.0.6943.121"),   # Redmi K70
    ("Pixel 8", "14", "134.0.6998.135"),      # Google Pixel 8
]

_COUNTRY_LANGUAGE_MAP: Dict[str, str] = {
    "cn": "zh-hans",
    "tw": "zh-hant",
    "hk": "zh-hant",
    "mo": "zh-hant",
    "sg": "en-sg",
    "jp": "ja-jp",
    "kr": "ko-kr",
    "us": "en-us",
    "gb": "en-gb",
    "uk": "en-gb",
    "ca": "en-ca",
    "au": "en-au",
    "de": "de-de",
    "fr": "fr-fr",
    "es": "es-es",
    "it": "it-it",
    "br": "pt-br",
    "in": "en-in",
}


def language_for_country(country: str) -> str:
    """Map an authoritative 2-letter Rewards country code to its matching X-Rewards-Language."""
    code = (country or "cn").strip().lower()
    return _COUNTRY_LANGUAGE_MAP.get(code, "en-us")


def _accept_language_for_country(country: str) -> str:
    lang = language_for_country(country)
    if lang == "zh-hans":
        return "zh-CN,zh;q=0.9,en;q=0.8"
    if lang == "zh-hant":
        return "zh-TW,zh;q=0.9,en;q=0.8"
    return f"{lang},en;q=0.9"


def get_or_create_mobile_device_profile(account: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """
    Load or stably generate a per-account Android device fingerprint persisted in
    <profile_dir>/mobile_device.json so accounts on the same host don't share identical headers.
    """
    dev_file: Optional[Path] = None
    if account:
        try:
            dev_file = get_mobile_device_file(account)
            if dev_file.exists():
                import json

                loaded = json.loads(dev_file.read_text(encoding="utf-8"))
                if (
                    isinstance(loaded, dict)
                    and loaded.get("user_agent")
                    and loaded.get("device_id")
                    and loaded.get("model")
                ):
                    loaded.setdefault("app_id", MOBILE_APP_ID)
                    return loaded
        except Exception:
            pass

    model, android_ver, chrome_ver = random.choice(_DEVICE_TEMPLATES)
    sapphire_ver = MOBILE_APP_ID.split("/", 1)[-1]
    ua = (
        f"Mozilla/5.0 (Linux; Android {android_ver}; {model}) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{chrome_ver} Mobile Safari/537.36 BingSapphire/{sapphire_ver}"
    )
    profile = {
        "model": model,
        "android_version": android_ver,
        "chrome_version": chrome_ver,
        "app_id": MOBILE_APP_ID,
        "device_id": str(uuid.uuid4()),
        "user_agent": ua,
    }
    if dev_file is not None:
        try:
            atomic_write_json(dev_file, profile)
        except Exception as e:
            logger.warn(f"保存移动设备配置失败: {e}", "mobile")
    return profile


def _persist_mobile_device_country(
    account: Optional[Dict[str, Any]],
    device_profile: Dict[str, str],
    country: str,
) -> None:
    """Persist discovered authoritative Rewards country into mobile_device.json to avoid mismatched headers."""
    c_low = (country or "").strip().lower()
    if not c_low or device_profile.get("country") == c_low:
        return
    device_profile["country"] = c_low
    if not account:
        return
    try:
        dev_file = get_mobile_device_file(account)
        atomic_write_json(dev_file, device_profile)
    except Exception:
        pass


def _build_oauth_headers(device_profile: Dict[str, str], country: str = "cn") -> Dict[str, str]:
    return {
        "User-Agent": device_profile["user_agent"],
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": _accept_language_for_country(country),
        "Content-Type": "application/x-www-form-urlencoded",
    }


def _build_mobile_headers(
    access_token: str,
    device_profile: Dict[str, str],
    country: str = "cn",
) -> Dict[str, str]:
    c_low = (country or "cn").strip().lower()
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json; charset=UTF-8",
        "Accept": "application/json",
        "Accept-Language": _accept_language_for_country(c_low),
        "User-Agent": device_profile["user_agent"],
        "X-Rewards-AppId": device_profile.get("app_id", MOBILE_APP_ID),
        "X-Rewards-PartnerId": MOBILE_PARTNER_ID,
        "X-Rewards-DeviceId": device_profile["device_id"],
        "X-Rewards-IsMobile": "true",
        "X-Rewards-Country": c_low,
        "X-Rewards-Language": language_for_country(c_low),
    }


def _load_token_cache(token_path: Path) -> Dict[str, Any]:
    data = read_encrypted_json(token_path, migrate=True, default={})
    return data if isinstance(data, dict) else {}


def _save_token_cache(token_path: Path, data: Dict[str, Any]) -> None:
    write_encrypted_json(token_path, data)


def _interruptible_sleep(seconds: float, stop_event=None) -> bool:
    """Sleep for `seconds` while waking promptly on stop_event. Returns False if stopped."""
    remaining = max(0.0, float(seconds))
    if remaining <= 0:
        return not (stop_event and stop_event.is_set())
    if stop_event is not None and hasattr(stop_event, "wait"):
        # Wait in short intervals so Ctrl+C / stop events respond promptly
        deadline = time.monotonic() + remaining
        while True:
            if stop_event.is_set():
                return False
            left = deadline - time.monotonic()
            if left <= 0:
                return True
            stop_event.wait(min(0.5, left))
    else:
        time.sleep(remaining)
        return True


def _exchange_refresh_token(
    refresh_token: str,
    device_profile: Dict[str, str],
    session=None,
) -> Optional[Dict[str, Any]]:
    own_session = session is None
    sess = session or create_http_session(impersonate="chrome", headers=_build_oauth_headers(device_profile))
    try:
        resp = sess.post(
            TOKEN_URL,
            data={
                "client_id": CLIENT_ID,
                "refresh_token": refresh_token,
                "scope": SCOPE,
                "grant_type": "refresh_token",
                "redirect_uri": REDIRECT_URI,
            },
            headers=_build_oauth_headers(device_profile),
            timeout=20,
        )
        if resp.status_code == 200:
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("access_token"):
                # Preserve existing refresh_token if OAuth server omits it on refresh
                if not payload.get("refresh_token"):
                    payload["refresh_token"] = refresh_token
                payload["expires_at"] = time.time() + int(payload.get("expires_in", 3600))
                return payload
        logger.warn(f"Refresh token 刷新返回状态 {resp.status_code}", "mobile")
    except Exception as e:
        logger.warn(f"Refresh token 刷新失败: {e}", "mobile")
    finally:
        if own_session:
            try:
                sess.close()
            except Exception:
                pass
    return None


def _bootstrap_oauth_via_driver(
    driver,
    device_profile: Dict[str, str],
    stop_event=None,
    session=None,
) -> Optional[Dict[str, Any]]:
    """
    Use the authenticated Edge WebDriver session to obtain an OAuth authorization code
    and exchange it for access_token + refresh_token using realistic mobile headers.
    """
    if stop_event and stop_event.is_set():
        return None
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
    try:
        main_win = driver.current_window_handle
        before = set(driver.window_handles)
        driver.execute_script("window.open(arguments[0], '_blank');", url)
    except Exception as e:
        if not (stop_event and stop_event.is_set()):
            logger.warn(f"打开移动应用 OAuth 授权页异常: {e}", "mobile")
        return None
    if not _interruptible_sleep(2.0, stop_event):
        return None
    try:
        new_ws = set(driver.window_handles) - before
        if new_ws:
            driver.switch_to.window(list(new_ws)[0])
    except Exception:
        if stop_event and stop_event.is_set():
            return None
        new_ws = set()

    code = None
    try:
        end = time.time() + 30
        while time.time() < end:
            if stop_event and stop_event.is_set():
                return None
            try:
                cur = driver.current_url or ""
            except Exception:
                if stop_event and stop_event.is_set():
                    return None
                break
            if cur.startswith(REDIRECT_URI) or "code=" in cur:
                parsed = urllib.parse.urlparse(cur)
                qs = urllib.parse.parse_qs(parsed.query)
                if "code" in qs and qs["code"]:
                    code = qs["code"][0]
                    break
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
                if stop_event and stop_event.is_set():
                    return None
            if not _interruptible_sleep(1.0, stop_event):
                return None
    finally:
        if not (stop_event and stop_event.is_set()):
            if new_ws:
                try:
                    driver.close()
                except Exception:
                    pass
            try:
                driver.switch_to.window(main_win)
            except Exception:
                try:
                    if driver.window_handles:
                        driver.switch_to.window(driver.window_handles[0])
                except Exception:
                    pass

    if stop_event and stop_event.is_set():
        return None

    if not code:
        logger.warn("未能自动提取移动应用 OAuth 授权码 (可能需要手动同意授权)。", "mobile")
        return None

    own_session = session is None
    sess = session or create_http_session(impersonate="chrome", headers=_build_oauth_headers(device_profile))
    try:
        logger.info("已获取移动应用 OAuth 授权码，正在通过安全 HTTP 会话交换访问令牌...", "mobile")
        resp = sess.post(
            TOKEN_URL,
            data={
                "client_id": CLIENT_ID,
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": REDIRECT_URI,
            },
            headers=_build_oauth_headers(device_profile),
            timeout=20,
        )
        if resp.status_code == 200:
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("access_token"):
                payload["expires_at"] = time.time() + int(payload.get("expires_in", 3600))
                logger.success("移动应用 OAuth 凭据初始化成功！", "mobile")
                return payload
        logger.warn(f"OAuth token 交换失败 ({resp.status_code}): {resp.text[:200]}", "mobile")
    except Exception as e:
        logger.warn(f"OAuth token 交换异常: {e}", "mobile")
    finally:
        if own_session:
            try:
                sess.close()
            except Exception:
                pass
    return None


def ensure_access_token(
    driver,
    account: Dict[str, Any],
    force_refresh: bool = False,
    device_profile: Optional[Dict[str, str]] = None,
    stop_event=None,
    session=None,
) -> Optional[str]:
    acc_id = (account or {}).get("id", "default")
    prof_dir = resolve_profile_dir(account) if account else None
    token_path = get_mobile_oauth_file(acc_id, prof_dir)
    cache = _load_token_cache(token_path)
    dev = device_profile or get_or_create_mobile_device_profile(account)

    if (
        not force_refresh
        and cache.get("access_token")
        and time.time() < float(cache.get("expires_at", 0)) - 300
    ):
        return str(cache["access_token"])

    if cache.get("refresh_token"):
        refreshed = _exchange_refresh_token(str(cache["refresh_token"]), dev, session=session)
        if refreshed:
            _save_token_cache(token_path, refreshed)
            return str(refreshed["access_token"])

    if driver is not None:
        fresh = _bootstrap_oauth_via_driver(driver, dev, stop_event=stop_event, session=session)
        if fresh:
            _save_token_cache(token_path, fresh)
            return str(fresh["access_token"])

    return None


def _is_same_local_date(iso_str: str) -> bool:
    """Compare an ISO timestamp (UTC/aware) against today's local calendar date."""
    raw = (iso_str or "").strip()
    if not raw:
        return False
    try:
        cleaned = re.sub(r"\.(\d{6})\d+", r".\1", raw)
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().date() == datetime.now().date()
    except Exception:
        return raw.startswith(datetime.now().strftime("%Y-%m-%d"))


def _fetch_dapi_me(
    access_token: str,
    device_profile: Dict[str, str],
    country: str = "cn",
    session=None,
) -> Tuple[int, Dict[str, Any]]:
    """Fetch /dapi/me safely; returns (status_code, json_dict)."""
    own_session = session is None
    headers = _build_mobile_headers(access_token, device_profile, country=country)
    sess = session or create_http_session(impersonate="chrome", headers=headers)
    try:
        resp = sess.get(
            DAPI_ME,
            params={"channel": "SAAndroid", "options": "613"},
            headers=headers,
            timeout=20,
        )
        if resp.status_code == 200:
            try:
                data = resp.json()
                return 200, (data if isinstance(data, dict) else {})
            except Exception as e:
                logger.warn(f"DAPI /me 响应 JSON 解析失败: {e}", "mobile")
                return 200, {}
        logger.warn(f"DAPI /me 请求返回 {resp.status_code}: {resp.text[:200]}", "mobile")
        return resp.status_code, {}
    except Exception as e:
        logger.warn(f"DAPI /me 请求异常: {e}", "mobile")
        return 0, {}
    finally:
        if own_session:
            try:
                sess.close()
            except Exception:
                pass


def _fetch_dapi_me_with_refresh(
    driver,
    account: Dict[str, Any],
    device_profile: Dict[str, str],
    country: str = "cn",
    stop_event=None,
    session=None,
) -> Tuple[Optional[str], Dict[str, Any]]:
    """
    Obtain access token and fetch /dapi/me.
    Handles HTTP 401 BEFORE reading promotions by forcing token refresh and re-fetching /dapi/me.
    """
    if stop_event and stop_event.is_set():
        return None, {}

    token = ensure_access_token(
        driver,
        account,
        force_refresh=False,
        device_profile=device_profile,
        stop_event=stop_event,
        session=session,
    )
    if not token or (stop_event and stop_event.is_set()):
        return None, {}

    status_code, me_data = _fetch_dapi_me(token, device_profile, country=country, session=session)
    if status_code == 401 and not (stop_event and stop_event.is_set()):
        logger.info("DAPI /me 返回 401，正在刷新 OAuth Token 并重新拉取账户状态...", "mobile")
        token = ensure_access_token(
            driver,
            account,
            force_refresh=True,
            device_profile=device_profile,
            stop_event=stop_event,
            session=session,
        )
        if not token or (stop_event and stop_event.is_set()):
            return None, {}
        status_code, me_data = _fetch_dapi_me(token, device_profile, country=country, session=session)

    if status_code != 200 or not me_data:
        return token, {}
    return token, me_data


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val))
    except Exception:
        return default


def _country_from_language_tag(lang: Any) -> str:
    """
    Extract a lowercase 2-letter country code ONLY when a BCP-47 language tag
    includes an explicit 2-letter region subtag (e.g. 'zh-CN' -> 'cn',
    'zh-TW' -> 'tw', 'en-US' -> 'us', 'zh-Hans-CN' -> 'cn').
    Bare language tags ('en', 'zh') or script-only tags ('zh-hans') return ''.
    """
    raw = str(lang or "").strip()
    if not raw:
        return ""
    parts = [p for p in re.split(r"[-_]", raw) if p]
    if len(parts) < 2:
        return ""
    last = parts[-1]
    if len(last) == 2 and last.isalpha():
        return last.lower()
    return ""


def _resolve_aligned_country(
    dapi_country: str,
    fallback_country: str = "",
    profile_language_country: str = "",
) -> str:
    """
    Pick AT MOST ONE aligned country candidate when DAPI country differs from the
    known web snapshot market or profile.attributes.language region subtag.
    """
    dc = (dapi_country or "").strip().lower()
    dc_cmp = "gb" if dc == "uk" else dc
    for cand in (fallback_country, profile_language_country):
        c = (cand or "").strip().lower()
        if len(c) == 2 and c.isalpha():
            c_cmp = "gb" if c == "uk" else c
            if c_cmp != dc_cmp:
                return c
    return ""


def _parse_dapi_me_summary(me_data: Dict[str, Any], oauth_ready: bool = True) -> Dict[str, Any]:
    """Parse /dapi/me payload into structured country, check-in, and Read-to-Earn fields."""
    resp_obj = me_data.get("response") if isinstance(me_data.get("response"), dict) else me_data
    if not isinstance(resp_obj, dict):
        resp_obj = {}

    profile = resp_obj.get("profile") or {}
    profile_attrs = profile.get("attributes") or {}
    country = str(
        profile_attrs.get("country")
        or resp_obj.get("country")
        or "cn"
    ).strip().lower() or "cn"
    profile_language = str(
        profile_attrs.get("language")
        or resp_obj.get("language")
        or ""
    ).strip()
    profile_language_country = _country_from_language_tag(profile_language)

    balance = _safe_int(resp_obj.get("balance"), 0)
    promos = resp_obj.get("promotions") or []
    if not isinstance(promos, list):
        promos = []

    checkin_found = False
    checkin_offer_id = ""
    checkin_done = False
    checkin_streak = 0

    read_found = False
    read_offer_id = ""
    read_cur = 0
    read_max = 0
    read_done = False

    for p in promos:
        if not isinstance(p, dict):
            continue
        attrs = p.get("attributes") or {}
        name = str(p.get("name") or "")
        offer_id = str(attrs.get("offerid") or "")
        promo_type = str(attrs.get("type") or "").lower()

        if promo_type == "checkin" or "dailycheckin" in name.lower() or "dailycheckin" in offer_id.lower():
            checkin_found = True
            if offer_id and not checkin_offer_id:
                checkin_offer_id = offer_id
            prog = _safe_int(attrs.get("progress"), 0)
            if prog > checkin_streak:
                checkin_streak = prog
            lu = str(attrs.get("last_updated") or "")
            if _is_same_local_date(lu) or str(attrs.get("complete", "")).lower() == "true":
                checkin_done = True

        if "readarticle" in offer_id.lower():
            read_found = True
            if offer_id and not read_offer_id:
                read_offer_id = offer_id
            p_cur = _safe_int(attrs.get("progress"), 0)
            p_max = _safe_int(attrs.get("max"), 0)
            lu = str(attrs.get("last_updated") or "").strip()
            stale_prev_day = bool(lu and not _is_same_local_date(lu))
            if stale_prev_day:
                p_cur = 0
                is_card_done = False
            else:
                is_card_done = str(attrs.get("complete", "")).lower() == "true" or (
                    p_max > 0 and p_cur >= p_max
                )
            read_cur = max(read_cur, p_cur)
            read_max = max(read_max, p_max)
            if is_card_done:
                read_done = True

    return {
        "oauth_ready": oauth_ready,
        "country": country,
        "profile_language": profile_language,
        "profile_language_country": profile_language_country,
        "balance": balance,
        "checkin_available": checkin_found,
        "checkin_offer_id": checkin_offer_id,
        "checkin_completed": checkin_done,
        "checkin_current": 1 if checkin_done else 0,
        "checkin_target": 1,
        "checkin_streak": checkin_streak,
        "read_to_earn_available": read_found,
        "read_to_earn_offer_id": read_offer_id,
        "read_to_earn_current": read_cur,
        "read_to_earn_max": read_max,
        "read_to_earn_completed": read_done,
        "raw": resp_obj,
    }


def fetch_dapi_summary(account: Dict[str, Any], stop_event=None) -> Optional[Dict[str, Any]]:
    """
    Browser-free DAPI /dapi/me summary for ApiRewardsInspector and RewardsInspector.
    Returns None cleanly if OAuth token is not cached or DAPI cannot be reached.
    """
    if not account or (stop_event and stop_event.is_set()):
        return None
    acc_id = account.get("id", "default")
    try:
        prof_dir = resolve_profile_dir(account)
        if not get_mobile_oauth_file(acc_id, prof_dir).exists():
            return None
    except Exception:
        return None

    device_profile = get_or_create_mobile_device_profile(account)
    initial_country = str(device_profile.get("country") or "cn").strip().lower() or "cn"
    session = create_http_session(
        impersonate="chrome",
        headers=_build_oauth_headers(device_profile, country=initial_country),
    )
    try:
        token, me_data = _fetch_dapi_me_with_refresh(
            driver=None,
            account=account,
            device_profile=device_profile,
            country=initial_country,
            stop_event=stop_event,
            session=session,
        )
        if not token or not me_data:
            return None
        summary = _parse_dapi_me_summary(me_data, oauth_ready=True)
        _persist_mobile_device_country(account, device_profile, summary.get("country", ""))
        return summary
    finally:
        try:
            session.close()
        except Exception:
            pass


def _post_type_103(
    access_token: str,
    device_profile: Dict[str, str],
    country: str,
    session=None,
) -> Tuple[int, int, str]:
    """Send single SAAndroid type=103 daily streak heartbeat for the authoritative account country."""
    own_session = session is None
    headers = _build_mobile_headers(access_token, device_profile, country=country)
    sess = session or create_http_session(impersonate="chrome", headers=headers)
    utc_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    try:
        r = sess.post(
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
        act_p = 0
        try:
            act_p = _safe_int(((r.json().get("response") or {}).get("activity") or {}).get("p", 0), 0)
        except Exception:
            pass
        logger.info(f"DAPI 移动连续心跳响应 (SAAndroid/{country}) [{r.status_code}] p={act_p}: {r.text[:200]}", "mobile")
        return r.status_code, act_p, r.text[:220]
    except Exception as e:
        logger.warn(f"DAPI 移动连续心跳异常 (SAAndroid/{country}): {e}", "mobile")
        return 0, 0, ""
    finally:
        if own_session:
            try:
                sess.close()
            except Exception:
                pass


def _resolve_read_delays(
    read_delay_min: Optional[float] = None,
    read_delay_max: Optional[float] = None,
) -> Tuple[float, float]:
    d_min = read_delay_min
    d_max = read_delay_max
    if d_min is None or d_max is None:
        try:
            cfg = load_config()
            b_cfg = cfg.get("browser") or {}
            if d_min is None:
                d_min = float(b_cfg.get("mobile_read_delay_min", 18.0))
            if d_max is None:
                d_max = float(b_cfg.get("mobile_read_delay_max", 42.0))
        except Exception:
            d_min = 18.0 if d_min is None else d_min
            d_max = 42.0 if d_max is None else d_max
    d_min = max(0.0, float(d_min))
    d_max = max(d_min, float(d_max))
    return d_min, d_max


def _run_read_to_earn_http(
    resp_obj: Dict[str, Any],
    headers: Dict[str, str],
    country: str,
    stop_event=None,
    session=None,
    read_delay_min: Optional[float] = None,
    read_delay_max: Optional[float] = None,
    driver=None,
    account: Optional[Dict[str, Any]] = None,
    device_profile: Optional[Dict[str, str]] = None,
    stats_out: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, int]:
    """
    Execute Read-to-Earn promotions via pure HTTP with human-like randomized delays
    (default 18-42s), stop_event cancellation, mid-loop 401 refresh, and immediate stop on p == 0 or completion.
    Returns (checked_ok, articles_posted).
    When the first article immediately returns p <= 0 with zero points earned (earned_total == 0),
    returns checked_ok=False so later retries today are not locked out.
    """
    checked = True
    articles_posted = 0
    earned_total = 0
    zero_p_abort = False
    initial_current = 0
    initial_max = 0
    d_min, d_max = _resolve_read_delays(read_delay_min, read_delay_max)
    own_session = session is None
    cur_headers = dict(headers)
    sess = session or create_http_session(impersonate="chrome", headers=cur_headers)
    try:
        promos = resp_obj.get("promotions") or []
        for p in promos:
            if not isinstance(p, dict):
                continue
            attrs = p.get("attributes") or {}
            offer_id = str(attrs.get("offerid") or "")
            if "readarticle" not in offer_id.lower():
                continue

            cur_pts = _safe_int(attrs.get("progress"), 0)
            max_pts = _safe_int(attrs.get("max"), 0)
            lu = str(attrs.get("last_updated") or "").strip()
            stale_prev_day = bool(lu and not _is_same_local_date(lu))
            if stale_prev_day:
                cur_pts = 0
                already_complete = False
            else:
                already_complete = str(attrs.get("complete", "")).lower() == "true" or (
                    max_pts > 0 and cur_pts >= max_pts
                )
            initial_current = max(initial_current, cur_pts)
            initial_max = max(initial_max, max_pts)
            if already_complete:
                logger.info(f"移动阅读赚积分任务 ({offer_id}) 已完成 ({cur_pts}/{max_pts})，跳过。", "mobile")
                continue

            remaining_articles = 10
            if max_pts > 0 and cur_pts < max_pts:
                # Typically 3 points per article; cap at 10
                remaining_articles = min(10, max(1, (max_pts - cur_pts + 2) // 3))

            logger.info(
                f"检测到移动阅读赚积分任务 ({offer_id}, 当前 {cur_pts}/{max_pts})，将以人类节奏 ({d_min:.0f}-{d_max:.0f}s/篇) 执行...",
                "mobile",
            )
            for idx in range(remaining_articles):
                if stop_event and stop_event.is_set():
                    checked = False
                    break
                if idx > 0:
                    delay = random.uniform(d_min, d_max)
                    if not _interruptible_sleep(delay, stop_event):
                        checked = False
                        break

                article_payload = {
                    "amount": 1,
                    "country": country,
                    "id": str(uuid.uuid4()),
                    "type": 101,
                    "attributes": {"offerid": offer_id},
                }
                r_art = sess.post(
                    DAPI_ACTIVITIES,
                    headers=cur_headers,
                    json=article_payload,
                    timeout=15,
                )
                if r_art.status_code == 401 and account and device_profile and not (stop_event and stop_event.is_set()):
                    logger.info(f"阅读任务 ({offer_id}) 返回 401，正在刷新 OAuth Token 后重试...", "mobile")
                    new_tok = ensure_access_token(
                        driver,
                        account,
                        force_refresh=True,
                        device_profile=device_profile,
                        stop_event=stop_event,
                        session=sess,
                    )
                    if new_tok:
                        cur_headers = _build_mobile_headers(new_tok, device_profile, country=country)
                        r_art = sess.post(
                            DAPI_ACTIVITIES,
                            headers=cur_headers,
                            json=article_payload,
                            timeout=15,
                        )

                if r_art.status_code not in (200, 201):
                    logger.warn(f"阅读任务 ({offer_id}) 返回状态 {r_art.status_code}，停止循环。", "mobile")
                    checked = False
                    break

                articles_posted += 1
                try:
                    act_p = _safe_int(((r_art.json().get("response") or {}).get("activity") or {}).get("p", 0), 0)
                except Exception:
                    act_p = 0
                if act_p <= 0:
                    if earned_total == 0:
                        checked = False
                        zero_p_abort = True
                    logger.info(
                        f"阅读任务 ({offer_id}) 返回 p=0（今日已达上限或受区域/重置窗口限制），立即停止。",
                        "mobile",
                    )
                    break
                earned_total += act_p
                cur_pts += act_p
                if max_pts > 0 and cur_pts >= max_pts:
                    logger.success(f"移动阅读赚积分任务已完成 ({cur_pts}/{max_pts})！", "mobile")
                    break
    except Exception as e:
        logger.warn(f"移动阅读任务异常: {e}", "mobile")
        checked = False
    finally:
        if isinstance(stats_out, dict):
            stats_out.update(
                {
                    "earned_total": earned_total,
                    "zero_p_abort": zero_p_abort,
                    "initial_current": initial_current,
                    "initial_max": initial_max,
                }
            )
        if own_session:
            try:
                sess.close()
            except Exception:
                pass
    return checked, articles_posted


def _resolve_effective_read_progress(
    summary: Dict[str, Any],
    read_stats: Optional[Dict[str, Any]],
    fallback_max: int = 0,
) -> Tuple[int, int]:
    """
    Prevent reporting a bogus 30/30 after an immediate p=0 abort when the pre-run
    Read-to-Earn counter was 0 and earned_total == 0.
    """
    cur = _safe_int((summary or {}).get("read_to_earn_current"), 0)
    mx = _safe_int((summary or {}).get("read_to_earn_max"), 0)
    if mx <= 0:
        mx = max(0, _safe_int(fallback_max, 0))
    if isinstance(read_stats, dict):
        if mx <= 0:
            mx = max(0, _safe_int(read_stats.get("initial_max"), 0))
        if (
            read_stats.get("zero_p_abort")
            and _safe_int(read_stats.get("earned_total"), 0) == 0
            and _safe_int(read_stats.get("initial_current"), 0) == 0
        ):
            cur = 0
    return cur, mx


def _send_type_103_with_alignment(
    access_token: str,
    device_profile: Dict[str, str],
    dapi_country: str,
    aligned_country: str = "",
    session=None,
    stop_event=None,
) -> Tuple[int, str, List[str]]:
    """
    Send primary SAAndroid type=103 heartbeat for `dapi_country`.
    If it returns p <= 0 and a single distinct `aligned_country` (from web_country or
    profile.attributes.language) is known, send AT MOST ONE targeted SAAndroid type=103
    for `aligned_country` using the exact same device profile.
    Returns (heartbeat_p, heartbeat_country, attempted_countries).
    """
    if stop_event and stop_event.is_set():
        return 0, dapi_country, []
    attempted: List[str] = [dapi_country]
    _, hb_p, _ = _post_type_103(access_token, device_profile, country=dapi_country, session=session)
    hb_country = dapi_country
    if hb_p <= 0 and aligned_country and not (stop_event and stop_event.is_set()):
        attempted.append(aligned_country)
        logger.info(
            f"DAPI 移动连续心跳 (SAAndroid/{dapi_country}) 返回 p=0，"
            f"使用账户语言/官网区域 ({aligned_country}) 补发一次 type=103...",
            "mobile",
        )
        _, fb_p, _ = _post_type_103(access_token, device_profile, country=aligned_country, session=session)
        if fb_p > 0:
            hb_p = fb_p
            hb_country = aligned_country
            logger.success(
                f"DAPI 移动连续心跳定向补发成功 (SAAndroid/{aligned_country})，实增 +{fb_p} 分！",
                "mobile",
            )
    return hb_p, hb_country, attempted


def run_mobile_checkin(
    driver=None,
    inspector=None,
    account: Optional[Dict[str, Any]] = None,
    stop_event=None,
    pre_tile: Optional[Dict[str, Any]] = None,
    skip_read_to_earn: bool = False,
    read_delay_min: Optional[float] = None,
    read_delay_max: Optional[float] = None,
    fallback_country: str = "",
    force_heartbeat: bool = False,
) -> Dict[str, Any]:
    """
    Execute mobile app daily check-in and Read-to-Earn purely via DAPI.
    Works 100% browser-free (driver=None, inspector=None) whenever OAuth token is cached/refreshable.
    Never probes spoofed countries or switches app identities mid-run.
    """
    if account is None and isinstance(inspector, dict):
        account = inspector
        inspector = None
    account = account or {}

    if stop_event and stop_event.is_set():
        return {
            "available": bool(pre_tile and pre_tile.get("target")),
            "completed": False,
            "stopped": True,
            "read_to_earn_checked": False,
        }

    logger.info("正在检查【移动应用每日签到】状态 (DAPI 轻量化模式)...", "mobile")
    device_profile = get_or_create_mobile_device_profile(account)
    initial_country = str(device_profile.get("country") or "cn").strip().lower() or "cn"
    session = create_http_session(
        impersonate="chrome",
        headers=_build_oauth_headers(device_profile, country=initial_country),
    )

    try:
        token, me_data = _fetch_dapi_me_with_refresh(
            driver=driver,
            account=account,
            device_profile=device_profile,
            country=initial_country,
            stop_event=stop_event,
            session=session,
        )
        if stop_event and stop_event.is_set():
            return {
                "available": bool(pre_tile and pre_tile.get("target")),
                "completed": False,
                "stopped": True,
                "read_to_earn_checked": False,
            }
        if not token:
            logger.warn("未获取到移动应用 OAuth Token（需浏览器首次授权初始化），本次跳过移动签到。", "mobile")
            return {
                "available": bool(pre_tile and pre_tile.get("target")),
                "completed": False,
                "read_to_earn_checked": False,
                "needs_oauth_bootstrap": True,
                "error": "no_oauth_token",
            }

        if not me_data:
            logger.warn("DAPI /me 暂不可用，本次跳过移动应用签到。", "mobile")
            return {
                "available": bool(pre_tile and pre_tile.get("target")),
                "completed": False,
                "read_to_earn_checked": False,
                "error": "dapi_me_failed",
            }

        summary_before = _parse_dapi_me_summary(me_data, oauth_ready=True)
        resp_obj = summary_before["raw"]
        country = summary_before["country"]
        aligned_country = _resolve_aligned_country(
            dapi_country=country,
            fallback_country=fallback_country,
            profile_language_country=summary_before.get("profile_language_country", ""),
        )
        _persist_mobile_device_country(account, device_profile, country)
        headers = _build_mobile_headers(token, device_profile, country=country)

        # Already completed check (from /dapi/me or pre_tile)
        pre_done = bool(pre_tile and pre_tile.get("target") and pre_tile.get("current", 0) >= pre_tile.get("target", 1))
        already_done = bool(summary_before["checkin_completed"] or pre_done)

        if already_done:
            heartbeat_p = 0
            heartbeat_country = country
            attempted_hb_countries: List[str] = []
            if force_heartbeat and not (stop_event and stop_event.is_set()):
                heartbeat_p, heartbeat_country, attempted_hb_countries = _send_type_103_with_alignment(
                    token,
                    device_profile,
                    dapi_country=country,
                    aligned_country=aligned_country,
                    session=session,
                    stop_event=stop_event,
                )

            read_checked = True
            read_posted = 0
            read_stats: Dict[str, Any] = {}
            if not skip_read_to_earn and not (stop_event and stop_event.is_set()):
                read_checked, read_posted = _run_read_to_earn_http(
                    resp_obj,
                    headers,
                    country,
                    stop_event=stop_event,
                    session=session,
                    read_delay_min=read_delay_min,
                    read_delay_max=read_delay_max,
                    driver=driver,
                    account=account,
                    device_profile=device_profile,
                    stats_out=read_stats,
                )

            final_summary = summary_before
            if (read_posted > 0 or heartbeat_p > 0) and not (stop_event and stop_event.is_set()):
                _, after_me = _fetch_dapi_me(token, device_profile, country=country, session=session)
                if after_me:
                    final_summary = _parse_dapi_me_summary(after_me, oauth_ready=True)

            eff_read_cur, eff_read_max = _resolve_effective_read_progress(
                final_summary,
                read_stats,
                fallback_max=summary_before.get("read_to_earn_max", 0),
            )
            if heartbeat_p > 0:
                logger.success(
                    f"移动应用连续心跳补发成功 ({heartbeat_country}, +{heartbeat_p} 分)，今日移动签到已完成。",
                    "mobile",
                )
            else:
                logger.success(
                    f"今日移动应用签到已完成 ({final_summary['checkin_current'] or 1}/{final_summary['checkin_target']})，已跳过重复签到。",
                    "mobile",
                )
            return {
                "available": True,
                "completed": True,
                "skipped": (read_posted == 0 and heartbeat_p <= 0),
                "current": max(1, final_summary["checkin_current"]),
                "target": final_summary["checkin_target"],
                "streak_days": final_summary["checkin_streak"],
                "read_to_earn_checked": read_checked,
                "read_to_earn_current": eff_read_cur,
                "read_to_earn_max": eff_read_max,
                "country": country,
                "dapi_country": country,
                "heartbeat_p": heartbeat_p,
                "heartbeat_country": heartbeat_country,
                "attempted_heartbeat_countries": attempted_hb_countries,
            }

        checkin_offerid = summary_before["checkin_offer_id"]
        if not checkin_offerid:
            logger.warn(
                f"DAPI 账户区域 [{country}] 当前未下发移动应用签到活动 (offerId 缺失，可能是跨区迁移过渡期)；为避免风控已安全跳过，不执行多区探测。",
                "mobile",
            )
            read_checked = True
            read_stats_geo: Dict[str, Any] = {}
            if not skip_read_to_earn and not (stop_event and stop_event.is_set()):
                read_checked, _ = _run_read_to_earn_http(
                    resp_obj,
                    headers,
                    country,
                    stop_event=stop_event,
                    session=session,
                    read_delay_min=read_delay_min,
                    read_delay_max=read_delay_max,
                    driver=driver,
                    account=account,
                    device_profile=device_profile,
                    stats_out=read_stats_geo,
                )
            eff_read_cur, eff_read_max = _resolve_effective_read_progress(
                summary_before,
                read_stats_geo,
                fallback_max=summary_before.get("read_to_earn_max", 0),
            )
            return {
                "available": False,
                "completed": False,
                "current": 0,
                "target": 1,
                "api_ok": False,
                "sapphire_done": False,
                "read_to_earn_checked": read_checked,
                "read_to_earn_current": eff_read_cur,
                "read_to_earn_max": eff_read_max,
                "geo_blocked": True,
                "country": country,
                "dapi_country": country,
                "heartbeat_p": 0,
            }

        # Compute local timezone offset for Gamification_Sapphire_DailyCheckIn
        local_offset = datetime.now().astimezone().utcoffset()
        offset_sec = int(local_offset.total_seconds()) if local_offset else 0
        sign = "-" if offset_sec < 0 else ""
        abs_sec = abs(offset_sec)
        oh, rem = divmod(abs_sec, 3600)
        om, os_ = divmod(rem, 60)
        tz_offset_str = f"{sign}{oh:02d}:{om:02d}:{os_:02d}"
        today_ymd = datetime.now().strftime("%Y%m%d")

        logger.info(
            f"DAPI 账户区域: {country} (lang={language_for_country(country)})，正在提交移动应用每日签到 ({checkin_offerid})...",
            "mobile",
        )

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

        checkin_ok = False
        heartbeat_p = 0
        heartbeat_country = country
        attempted_hb_countries: List[str] = []
        try:
            r = session.post(DAPI_ACTIVITIES, headers=headers, json=payload_101, timeout=20)
            logger.info(f"DAPI 签到响应 [{r.status_code}]: {r.text[:240]}", "mobile")
            if r.status_code == 401:
                new_token = ensure_access_token(
                    driver,
                    account,
                    force_refresh=True,
                    device_profile=device_profile,
                    stop_event=stop_event,
                    session=session,
                )
                if new_token:
                    token = new_token
                    headers = _build_mobile_headers(token, device_profile, country=country)
                    r = session.post(DAPI_ACTIVITIES, headers=headers, json=payload_101, timeout=20)
                    logger.info(f"重试 DAPI 签到响应 [{r.status_code}]: {r.text[:240]}", "mobile")

            if r.status_code in (200, 201):
                checkin_ok = True
                if not (stop_event and stop_event.is_set()):
                    heartbeat_p, heartbeat_country, attempted_hb_countries = _send_type_103_with_alignment(
                        token,
                        device_profile,
                        dapi_country=country,
                        aligned_country=aligned_country,
                        session=session,
                        stop_event=stop_event,
                    )
        except Exception as e:
            logger.warn(f"DAPI 签到请求异常: {e}", "mobile")

        # Execute Read-to-Earn with human-like randomized delays
        read_checked = True
        read_stats_main: Dict[str, Any] = {}
        if not skip_read_to_earn and not (stop_event and stop_event.is_set()):
            read_checked, _ = _run_read_to_earn_http(
                resp_obj,
                headers,
                country,
                stop_event=stop_event,
                session=session,
                read_delay_min=read_delay_min,
                read_delay_max=read_delay_max,
                driver=driver,
                account=account,
                device_profile=device_profile,
                stats_out=read_stats_main,
            )

        # Verify daily check-in and Read-to-Earn purely via /dapi/me (zero browser reloads!)
        summary_after = summary_before
        if not (stop_event and stop_event.is_set()):
            if _interruptible_sleep(1.2, stop_event):
                _, after_me = _fetch_dapi_me(token, device_profile, country=country, session=session)
                if after_me:
                    summary_after = _parse_dapi_me_summary(after_me, oauth_ready=True)

        eff_read_cur, eff_read_max = _resolve_effective_read_progress(
            summary_after,
            read_stats_main,
            fallback_max=summary_before.get("read_to_earn_max", 0),
        )

        if stop_event and stop_event.is_set():
            return {
                "available": True,
                "completed": bool(summary_after["checkin_completed"] or heartbeat_p > 0),
                "stopped": True,
                "current": 1 if (summary_after["checkin_completed"] or heartbeat_p > 0) else 0,
                "target": 1,
                "streak_days": summary_after["checkin_streak"],
                "api_ok": checkin_ok,
                "sapphire_done": bool(summary_after["checkin_completed"] or heartbeat_p > 0),
                "read_to_earn_checked": False,
                "read_to_earn_current": eff_read_cur,
                "read_to_earn_max": eff_read_max,
                "geo_blocked": False,
                "country": country,
                "dapi_country": country,
                "heartbeat_p": heartbeat_p,
                "heartbeat_country": heartbeat_country,
                "attempted_heartbeat_countries": attempted_hb_countries,
            }

        sapphire_done_today = bool(
            summary_after["checkin_completed"]
            or summary_after["checkin_streak"] > summary_before["checkin_streak"]
            or heartbeat_p > 0
        )

        error_code: Optional[str] = None
        if sapphire_done_today:
            hb_note = f", 心跳={heartbeat_country}/+{heartbeat_p}" if heartbeat_p > 0 else ""
            logger.success(
                f"移动应用每日签到 DAPI 核验成功 (区域={country}{hb_note}, 连续={summary_after['checkin_streak']} 天, "
                f"阅读={eff_read_cur}/{eff_read_max})！",
                "mobile",
            )
            geo_blocked = False
        elif checkin_ok:
            geo_blocked = True
            logger.warn(
                f"DAPI 签到请求已提交但今日记录未更新（账户区域 [{country}] 可能与当前网络区域尚未同步）；"
                "为防风控不进行跨区探测，已安全跳过。",
                "mobile",
            )
        else:
            geo_blocked = False
            error_code = "dapi_checkin_failed"
            logger.warn(
                f"DAPI 签到请求未成功送达（网络或服务临时异常），保留当日重试机会。",
                "mobile",
            )

        res_payload: Dict[str, Any] = {
            "available": True,
            "completed": sapphire_done_today,
            "current": 1 if sapphire_done_today else 0,
            "target": 1,
            "streak_days": summary_after["checkin_streak"],
            "api_ok": checkin_ok,
            "sapphire_done": sapphire_done_today,
            "read_to_earn_checked": read_checked,
            "read_to_earn_current": eff_read_cur,
            "read_to_earn_max": eff_read_max,
            "geo_blocked": geo_blocked,
            "country": country,
            "dapi_country": country,
            "heartbeat_p": heartbeat_p,
            "heartbeat_country": heartbeat_country,
        }
        if error_code:
            res_payload["error"] = error_code
        return res_payload
    finally:
        try:
            session.close()
        except Exception:
            pass
