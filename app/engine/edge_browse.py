# -*- coding: utf-8 -*-
"""
Reliable Microsoft Edge 30-minute browsing streak engine.
Key anti-risk-control & reliability design:
- Runs in a real non-headless Edge window pushed behind active windows via Z-order
  (keeping normal on-screen geometry & native Edge telemetry intact).
- Zero synthetic focus/visibilitychange event spoofing.
- Diverse pool of genuine MSN / Bing / Microsoft news & knowledge pages shuffled per run.
- Human-jittered scroll (35-75s), page switch (140-240s), and progress check (240-360s) intervals.
- Checks progress via in-browser /api/getuserinfo?type=1 first before falling back to DOM reload.
"""

from __future__ import annotations

import json
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from app.engine.browser import (
    human_sleep,
    interruptible_sleep,
    send_browser_to_background,
    simulate_scroll,
    wait_for_document_ready,
)
from app.engine.inspector import DASHBOARD_URL, RewardsInspector
from app.logger import logger

EDGE_STREAK_LAUNCH_URL = (
    "https://www.microsoft.com/rewards/edge-browsing-streak"
    "?form=ML2WHL&OCID=ML2WHL&PUBL=RewardsDO&CREA=ML2WHL&pl=launch"
)
BING_STREAK_ACTIVATE_URL = "https://www.bing.com/?rwgbopen=1&FORM=rwbsl1"

_EDGE_PROFILE_SIGNIN_WARN = (
    "检测到 Edge 浏览器 Profile 尚未登录微软账号（仅网页登录无法激活 Edge 30 分钟浏览计时），"
    "请点「登录账号」并在第 1 个标签页 edge://settings/profiles 登录对应微软账号！"
)

BROWSE_URLS: List[str] = [
    "https://www.msn.cn/zh-cn",
    "https://www.msn.cn/zh-cn/news",
    "https://www.msn.cn/zh-cn/weather",
    "https://www.msn.cn/zh-cn/lifestyle",
    "https://www.msn.cn/zh-cn/money",
    "https://www.msn.cn/zh-cn/sports",
    "https://www.msn.cn/zh-cn/autos",
    "https://www.msn.cn/zh-cn/health",
    "https://www.msn.cn/zh-cn/travel",
    "https://www.msn.cn/zh-cn/entertainment",
    "https://www.msn.cn/zh-cn/foodanddrink",
    "https://cn.bing.com/news",
    "https://cn.bing.com/images/trending",
    "https://cn.bing.com/videos/trending",
    "https://cn.bing.com/maps",
    "https://cn.bing.com/dict",
    "https://www.microsoft.com/zh-cn/",
    "https://www.microsoft.com/zh-cn/edge",
    "https://www.microsoft.com/zh-cn/windows",
    "https://learn.microsoft.com/zh-cn/",
    "https://news.microsoft.com/",
]


def _extract_edge_tile_from_getuserinfo(data: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """
    Attempt to parse Edge 30-min browsing progress from /api/getuserinfo?type=1 JSON.
    Returns {'current': int, 'target': int} if present, else None (allowing DOM fallback).
    """
    if not isinstance(data, dict):
        return None
    dashboard = data.get("dashboard") if isinstance(data.get("dashboard"), dict) else data
    if not isinstance(dashboard, dict):
        return None

    candidates: List[Dict[str, Any]] = []
    for key in ("morePromotions", "promotionalItems"):
        val = dashboard.get(key)
        if isinstance(val, list):
            candidates.extend(x for x in val if isinstance(x, dict))

    promotional_item = dashboard.get("promotionalItem")
    if isinstance(promotional_item, dict):
        candidates.append(promotional_item)

    for item in candidates:
        blob = " ".join(
            str(item.get(k) or "")
            for k in ("name", "title", "description", "promotionType", "offerId")
        ).lower()
        if "edge" in blob and any(tok in blob for tok in ("brows", "streak", "minute", "30", "浏览", "分钟")):
            tgt = int(item.get("activityProgressMax") or item.get("pointProgressMax") or 0)
            cur = int(item.get("activityProgress") or item.get("pointProgress") or 0)
            if 10 <= tgt <= 60:
                return {"current": cur, "target": tgt}
            if item.get("complete") is True and tgt > 0:
                return {"current": tgt, "target": tgt}
    return None


def is_edge_profile_signed_in(profile_dir: Optional[Union[Path, str]]) -> Optional[bool]:
    """
    Read-only detection of whether the Edge browser Profile itself is signed into a Microsoft account.
    Microsoft Edge 30-min browsing telemetry requires browser-level Profile sign-in (edge://settings/profiles),
    not just web cookies on rewards.bing.com.
    Supports both Default and non-Default active profile subdirectories (e.g. "Profile 1") via
    Local State `profile.last_used` / `profile.info_cache` and `<subdir>/Preferences`.
    Returns:
      - True  if any active profile's Preferences has non-empty account_info OR Local State
              profile.info_cache entry indicates sign-in (user_name / gaia_id / is_consented_primary_account=True).
      - False if at least one file was parsed cleanly and none indicate Profile sign-in.
      - None  if profile_dir is omitted or files are missing / unparseable (never false-warn).
    """
    if not profile_dir:
        return None
    try:
        base = Path(profile_dir)
    except Exception:
        return None

    def _is_safe_subdir_name(name: Any) -> bool:
        if not isinstance(name, str):
            return False
        s = name.strip()
        return bool(s) and "/" not in s and "\\" not in s and s not in (".", "..")

    local_signed_in: Optional[bool] = None
    last_used = ""
    cache_keys: List[str] = []
    local_state_path = base / "Local State"
    if local_state_path.is_file():
        try:
            ls_data = json.loads(local_state_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(ls_data, dict):
                profile_sec = ls_data.get("profile")
                if isinstance(profile_sec, dict):
                    raw_last = profile_sec.get("last_used")
                    if _is_safe_subdir_name(raw_last):
                        last_used = raw_last.strip()
                    cache = profile_sec.get("info_cache")
                    if isinstance(cache, dict):
                        ordered_keys: List[str] = []
                        if last_used and last_used in cache:
                            ordered_keys.append(last_used)
                        if "Default" in cache and "Default" not in ordered_keys:
                            ordered_keys.append("Default")
                        for k in cache.keys():
                            if k not in ordered_keys:
                                ordered_keys.append(k)
                        cache_keys = [k for k in ordered_keys if _is_safe_subdir_name(k)]

                        for k in ordered_keys:
                            entry = cache.get(k)
                            if not isinstance(entry, dict):
                                continue
                            has_user = bool(str(entry.get("user_name") or "").strip())
                            has_gaia = bool(str(entry.get("gaia_id") or "").strip())
                            consented = bool(entry.get("is_consented_primary_account"))
                            if has_user or has_gaia or consented:
                                local_signed_in = True
                                break
                            if local_signed_in is None:
                                local_signed_in = False
        except Exception:
            pass

    candidate_subdirs: List[str] = []
    for name in ([last_used] if last_used else []) + ["Default"] + cache_keys:
        if _is_safe_subdir_name(name) and name not in candidate_subdirs:
            candidate_subdirs.append(name)

    try:
        if base.is_dir():
            extra_profiles = sorted(
                p.name
                for p in base.iterdir()
                if p.is_dir() and p.name.startswith("Profile ") and _is_safe_subdir_name(p.name)
            )
            for name in extra_profiles:
                if name not in candidate_subdirs:
                    candidate_subdirs.append(name)
    except Exception:
        pass

    prefs_signed_in: Optional[bool] = None
    for subdir in candidate_subdirs:
        prefs_path = base / subdir / "Preferences"
        if not prefs_path.is_file():
            continue
        try:
            prefs_data = json.loads(prefs_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(prefs_data, dict) and "account_info" in prefs_data:
                acct_info = prefs_data.get("account_info")
                if isinstance(acct_info, list):
                    if any(bool(item) for item in acct_info):
                        prefs_signed_in = True
                        break
                    if prefs_signed_in is None:
                        prefs_signed_in = False
        except Exception:
            continue

    if prefs_signed_in is True or local_signed_in is True:
        return True
    if prefs_signed_in is False or local_signed_in is False:
        return False
    return None


def _is_driver_headless(driver) -> bool:
    mar_mode = str(getattr(driver, "_mar_mode", "") or "").strip().lower()
    if mar_mode == "headless":
        return True
    if mar_mode in ("visible", "background_window"):
        return False

    caps = getattr(driver, "capabilities", None) or {}
    if isinstance(caps, dict):
        for opt_key in ("ms:edgeOptions", "goog:chromeOptions"):
            args = (caps.get(opt_key) or {}).get("args") or []
            if any("--headless" in str(a).lower() for a in args):
                return True

    try:
        ua = str(driver.execute_script("return navigator.userAgent || '';") or "").lower()
        if "headless" in ua:
            return True
    except Exception:
        pass
    return False


def _call_get_edge_tile(inspector: RewardsInspector, stop_event=None, force_reload: bool = False):
    try:
        return inspector.get_edge_browse_tile(stop_event=stop_event, force_reload=force_reload)
    except TypeError:
        try:
            return inspector.get_edge_browse_tile(stop_event=stop_event)
        except TypeError:
            return inspector.get_edge_browse_tile()


def _check_edge_progress(
    driver,
    inspector: RewardsInspector,
    browse_tab: str,
    check_tab: str,
    stop_event=None,
) -> Dict[str, Any]:
    if stop_event and stop_event.is_set():
        return {"current": 0, "target": 30}
    try:
        driver.switch_to.window(check_tab)
        cur_url = (driver.current_url or "").lower()
        if "rewards.bing.com" not in cur_url:
            driver.get(DASHBOARD_URL)
            wait_for_document_ready(driver, 15, stop_event=stop_event)
            if interruptible_sleep(1.5, stop_event):
                return {"current": 0, "target": 30}

        if stop_event and stop_event.is_set():
            return {"current": 0, "target": 30}

        # 1. Try fast in-browser getuserinfo API first (no full DOM reload)
        try:
            from app.engine.rewards_api import fetch_getuserinfo_in_browser  # type: ignore

            raw = fetch_getuserinfo_in_browser(driver, stop_event=stop_event)
            api_tile = _extract_edge_tile_from_getuserinfo(raw)
            if api_tile and api_tile.get("target"):
                return api_tile
        except Exception:
            if stop_event and stop_event.is_set():
                return {"current": 0, "target": 30}

        if stop_event and stop_event.is_set():
            return {"current": 0, "target": 30}

        # 2. Fallback to DOM dashboard/earn tile inspection WITH forced reload so check_tab
        # never reads a frozen/stale /dashboard DOM from earlier in the session!
        tile = _call_get_edge_tile(inspector, stop_event=stop_event, force_reload=True)
        return tile or {"current": 0, "target": 30}
    except Exception:
        if stop_event and stop_event.is_set():
            return {"current": 0, "target": 30}
        raise
    finally:
        if not (stop_event and stop_event.is_set()):
            try:
                driver.switch_to.window(browse_tab)
            except Exception:
                pass


def run_edge_30min_browsing(
    driver,
    inspector: RewardsInspector,
    max_extra_minutes: int = 15,
    stop_event=None,
    progress_cb=None,
    initial_tile: Optional[Dict[str, Any]] = None,
    max_stalls: Optional[int] = None,
    profile_dir: Optional[Union[Path, str]] = None,
) -> Dict[str, Any]:
    """
    Execute Edge 30-minute browsing streak until verified 30/30, stall cutoff, or dynamic timeout.
    """
    if stop_event and stop_event.is_set():
        logger.info("Edge 浏览打卡已响应停止信号，跳过执行。", "edge_browse")
        return {"available": False, "completed": False, "current_min": 0, "target_min": 30}

    logger.info("正在检查【Edge 30 分钟浏览打卡】进度...", "edge_browse")
    try:
        edge_tile = (
            initial_tile
            if (initial_tile and initial_tile.get("target"))
            else _call_get_edge_tile(inspector, stop_event=stop_event, force_reload=False)
        )
    except Exception:
        if stop_event and stop_event.is_set():
            logger.info("Edge 浏览打卡已响应停止信号，安全退出。", "edge_browse")
            return {"available": False, "completed": False, "current_min": 0, "target_min": 30}
        raise

    if stop_event and stop_event.is_set():
        logger.info("Edge 浏览打卡已响应停止信号，安全退出。", "edge_browse")
        return {"available": bool(edge_tile), "completed": False, "current_min": 0, "target_min": 30}

    if not edge_tile:
        logger.info("当前账号未包含【Microsoft Edge 30分钟浏览】卡片，跳过。", "edge_browse")
        return {"available": False, "completed": True, "current_min": 0, "target_min": 30}

    cur_min = int(edge_tile.get("current", 0) or 0)
    tgt_min = int(edge_tile.get("target", 30) or 30)

    if cur_min >= tgt_min:
        logger.success(f"Edge 浏览打卡已达标 ({cur_min}/{tgt_min} 分钟)，跳过。", "edge_browse")
        return {"available": True, "completed": True, "current_min": cur_min, "target_min": tgt_min}

    is_headless = _is_driver_headless(driver)
    stall_limit = max(1, int(max_stalls)) if max_stalls is not None else (2 if is_headless else 4)
    reactivate_at = 1 if stall_limit <= 2 else 2

    if is_edge_profile_signed_in(profile_dir) is False:
        logger.warn(_EDGE_PROFILE_SIGNIN_WARN, "edge_browse")

    needed = max(1, tgt_min - cur_min)
    max_wait_min = min(50, max(20, needed + max_extra_minutes))
    if is_headless:
        logger.warn(
            "当前处于无头 (headless) 模式：Microsoft Edge 原生 30 分钟浏览计时通常依赖有界面窗口，"
            f"若连续 {stall_limit} 次核验无增长将提前中止以避免白白空转。",
            "edge_browse",
        )
    logger.info(
        f"当前 Edge 浏览进度: {cur_min}/{tgt_min} 分钟，预计还需 {needed} 分钟 (最长等待 {max_wait_min} 分钟)。",
        "edge_browse",
    )

    browse_tab = None
    check_tab = None
    try:
        # Keep Edge behind Z-order (normal on-screen coords) when running non-headless
        if not is_headless:
            send_browser_to_background(driver)

        # Trigger official streak activation beacons
        for act_url in (EDGE_STREAK_LAUNCH_URL, BING_STREAK_ACTIVATE_URL):
            if stop_event and stop_event.is_set():
                break
            try:
                driver.get(act_url)
                if human_sleep(2.5, 4.0, stop_event):
                    break
            except Exception:
                if stop_event and stop_event.is_set():
                    break

        if stop_event and stop_event.is_set():
            logger.info("Edge 浏览打卡已响应停止信号，安全退出。", "edge_browse")
            return {"available": True, "completed": False, "current_min": cur_min, "target_min": tgt_min}

        browse_tab = driver.current_window_handle
        before_handles = set(driver.window_handles)
        driver.execute_script("window.open(arguments[0], '_blank');", DASHBOARD_URL)
        if human_sleep(0.8, 1.4, stop_event):
            logger.info("Edge 浏览打卡已响应停止信号，安全退出。", "edge_browse")
            return {"available": True, "completed": False, "current_min": cur_min, "target_min": tgt_min}
        new_tabs = [w for w in driver.window_handles if w not in before_handles]
        check_tab = new_tabs[0] if new_tabs else browse_tab
        driver.switch_to.window(browse_tab)

        urls = list(BROWSE_URLS)
        random.shuffle(urls)
        idx = 0
        try:
            driver.get(urls[0])
            wait_for_document_ready(driver, 15, stop_event=stop_event)
        except Exception:
            if stop_event and stop_event.is_set():
                logger.info("Edge 浏览打卡已响应停止信号，安全退出。", "edge_browse")
                return {"available": True, "completed": False, "current_min": cur_min, "target_min": tgt_min}

        start_ts = time.time()
        last_check_ts = start_ts
        last_nav_ts = start_ts
        next_nav_interval = random.uniform(140.0, 240.0)
        next_check_interval = random.uniform(240.0, 360.0)
        last_progress_min = cur_min
        stall_count = 0

        while not (stop_event and stop_event.is_set()):
            elapsed_min = (time.time() - start_ts) / 60.0
            if elapsed_min >= max_wait_min:
                logger.warn(f"已达最大等待时长 ({max_wait_min} 分钟)，执行最终进度核验...", "edge_browse")
                break

            # Natural reading scroll without any synthetic focus/visibilitychange events
            simulate_scroll(driver, steps=random.randint(2, 4), stop_event=stop_event)
            if stop_event and stop_event.is_set():
                break

            # Instant-interruptible jittered reading pause (35-75s)
            scroll_wait = random.uniform(35.0, 75.0)
            if interruptible_sleep(scroll_wait, stop_event):
                break

            now_ts = time.time()

            # Switch page every 140-240s with fresh jitter
            if now_ts - last_nav_ts >= next_nav_interval:
                last_nav_ts = now_ts
                next_nav_interval = random.uniform(140.0, 240.0)
                idx += 1
                if idx >= len(urls):
                    random.shuffle(urls)
                    idx = 0
                try:
                    driver.get(urls[idx])
                    wait_for_document_ready(driver, 15, stop_event=stop_event)
                except Exception:
                    if stop_event and stop_event.is_set():
                        break

            if stop_event and stop_event.is_set():
                break

            # Check server-side progress every 240-360s with fresh jitter
            if now_ts - last_check_ts >= next_check_interval:
                last_check_ts = now_ts
                next_check_interval = random.uniform(240.0, 360.0)
                prog = _check_edge_progress(driver, inspector, browse_tab, check_tab, stop_event=stop_event)
                if stop_event and stop_event.is_set():
                    break
                cur_min = int(prog.get("current", cur_min) or cur_min)
                tgt_min = int(prog.get("target", tgt_min) or tgt_min)
                logger.info(
                    f"Edge 浏览实时进度核验: {cur_min}/{tgt_min} 分钟 (已持续 {elapsed_min:.1f} 分钟)",
                    "edge_browse",
                )
                if progress_cb:
                    progress_cb(cur_min, tgt_min)

                if cur_min >= tgt_min:
                    logger.success(f"Edge 浏览打卡已完成: {cur_min}/{tgt_min} 分钟！", "edge_browse")
                    return {"available": True, "completed": True, "current_min": cur_min, "target_min": tgt_min}

                if cur_min <= last_progress_min:
                    stall_count += 1
                    if stall_count >= stall_limit:
                        if is_edge_profile_signed_in(profile_dir) is False:
                            logger.warn(_EDGE_PROFILE_SIGNIN_WARN, "edge_browse")
                            mode_tip = "（已检测到 Edge 浏览器 Profile 未登录微软账号，请在 edge://settings/profiles 登录后重试）"
                        elif is_headless:
                            mode_tip = (
                                "（无头模式若未完成 Edge Profile 登录或遥测未激活将无法计时，"
                                "请确认已在 edge://settings/profiles 登录微软账号，或尝试切换为 background_window / visible）"
                            )
                        else:
                            mode_tip = "（请确认 Edge 浏览器配置已在 edge://settings/profiles 正常登录并同步）"
                        logger.warn(
                            f"Edge 浏览分钟数连续 {stall_count} 次核验无增长 (停滞在 {cur_min}/{tgt_min} 分钟)，提前终止以避免空转{mode_tip}。",
                            "edge_browse",
                        )
                        return {
                            "available": True,
                            "completed": False,
                            "current_min": cur_min,
                            "target_min": tgt_min,
                            "stalled": True,
                        }
                    if stall_count >= reactivate_at:
                        logger.warn(f"Edge 浏览分钟数连续 {stall_count} 次未增长，正在重新激活遥测信标...", "edge_browse")
                        for act_url in (EDGE_STREAK_LAUNCH_URL, BING_STREAK_ACTIVATE_URL):
                            if stop_event and stop_event.is_set():
                                break
                            try:
                                driver.get(act_url)
                                if human_sleep(2.0, 3.5, stop_event):
                                    break
                            except Exception:
                                if stop_event and stop_event.is_set():
                                    break
                        if stop_event and stop_event.is_set():
                            break
                        idx = (idx + 1) % len(urls)
                        try:
                            driver.get(urls[idx])
                            wait_for_document_ready(driver, 15, stop_event=stop_event)
                        except Exception:
                            if stop_event and stop_event.is_set():
                                break
                    else:
                        logger.warn(f"Edge 浏览分钟数连续 {stall_count} 次未增长，继续观察下一次核验...", "edge_browse")
                else:
                    stall_count = 0
                last_progress_min = cur_min

        # Final check (skip if explicitly stopped by user to exit quickly)
        if stop_event and stop_event.is_set():
            logger.info(f"Edge 浏览打卡已手动停止 (当前 {cur_min}/{tgt_min} 分钟)。", "edge_browse")
            return {"available": True, "completed": cur_min >= tgt_min, "current_min": cur_min, "target_min": tgt_min}

        final_prog = _check_edge_progress(driver, inspector, browse_tab, check_tab, stop_event=stop_event)
        cur_min = int(final_prog.get("current", cur_min) or cur_min)
        tgt_min = int(final_prog.get("target", tgt_min) or tgt_min)
        done = cur_min >= tgt_min
        if done:
            logger.success(f"最终 Edge 浏览进度: {cur_min}/{tgt_min} 分钟 (已完成)", "edge_browse")
        else:
            logger.warn(f"最终 Edge 浏览进度: {cur_min}/{tgt_min} 分钟 (未满 {tgt_min} 分钟)", "edge_browse")
        return {"available": True, "completed": done, "current_min": cur_min, "target_min": tgt_min}
    except Exception:
        if stop_event and stop_event.is_set():
            logger.info(f"Edge 浏览打卡已响应停止信号并退出 (当前 {cur_min}/{tgt_min} 分钟)。", "edge_browse")
            return {"available": True, "completed": cur_min >= tgt_min, "current_min": cur_min, "target_min": tgt_min}
        raise
    finally:
        if not (stop_event and stop_event.is_set()):
            if check_tab and check_tab != browse_tab:
                try:
                    driver.switch_to.window(check_tab)
                    driver.close()
                except Exception:
                    pass
            if browse_tab:
                try:
                    driver.switch_to.window(browse_tab)
                except Exception:
                    try:
                        if driver.window_handles:
                            driver.switch_to.window(driver.window_handles[0])
                    except Exception:
                        pass
