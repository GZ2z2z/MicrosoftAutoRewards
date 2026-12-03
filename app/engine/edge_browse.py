# -*- coding: utf-8 -*-
"""
Reliable Microsoft Edge 30-minute browsing streak engine.
Key improvements over legacy implementation:
- Runs in a real non-headless Edge window pushed unobtrusively behind active windows
  (native Edge telemetry pauses if minimized or stripped of Edge features).
- Keeps browsing tab alive while checking progress in a secondary tab every 5 minutes.
- Detects stalls (2 consecutive checks with 0 progress) and re-triggers official streak beacons.
- Reports honest truth: returns True ONLY if verified current >= target (30/30).
"""

from __future__ import annotations

import random
import time
from typing import Any, Dict

from app.engine.browser import send_browser_to_background, simulate_scroll, wait_for_document_ready
from app.engine.inspector import DASHBOARD_URL, RewardsInspector
from app.logger import logger

EDGE_STREAK_LAUNCH_URL = (
    "https://www.microsoft.com/rewards/edge-browsing-streak"
    "?form=ML2WHL&OCID=ML2WHL&PUBL=RewardsDO&CREA=ML2WHL&pl=launch"
)
BING_STREAK_ACTIVATE_URL = "https://www.bing.com/?rwgbopen=1&FORM=rwbsl1"

BROWSE_URLS = [
    "https://www.msn.cn/zh-cn",
    "https://www.bing.com/news",
    "https://www.bing.com/search?q=%E7%A7%91%E6%8A%80%E5%89%8D%E6%B2%BF%E6%96%B0%E9%97%BB&FORM=HDRSC1",
    "https://www.bing.com/search?q=James+Webb+Space+Telescope+images&FORM=HDRSC1",
    "https://www.bing.com/search?q=%E4%B8%96%E7%95%8C%E8%87%AA%E7%84%B6%E9%81%97%E4%BA%A7%E9%A3%8E%E5%85%89&FORM=HDRSC1",
    "https://www.bing.com/search?q=renewable+energy+solar+technology&FORM=HDRSC1",
    "https://www.bing.com/search?q=%E6%B7%B1%E6%B5%B7%E6%8E%A2%E7%B4%A2%E4%B8%8E%E6%B5%B7%E6%B4%8B%E7%A7%91%E5%AD%A6&FORM=HDRSC1",
    "https://www.bing.com/search?q=%E5%A4%A9%E6%96%87%E5%AD%A6%E6%9C%80%E6%96%B0%E5%8F%91%E7%8E%B0&FORM=HDRSC1",
]


def _check_edge_progress(driver, inspector: RewardsInspector, browse_tab: str, check_tab: str) -> Dict[str, Any]:
    driver.switch_to.window(check_tab)
    driver.get(DASHBOARD_URL)
    wait_for_document_ready(driver, 15)
    time.sleep(3.0)
    dash = inspector._parse_dashboard()
    tile = (dash.get("activities") or {}).get("edgeBrowse")
    driver.switch_to.window(browse_tab)
    return tile or {"current": 0, "target": 30}


def run_edge_30min_browsing(
    driver,
    inspector: RewardsInspector,
    max_extra_minutes: int = 15,
    stop_event=None,
    progress_cb=None,
) -> Dict[str, Any]:
    """
    Execute Edge 30-minute browsing streak until verified 30/30 or dynamic timeout.
    """
    logger.info("正在检查【Edge 30 分钟浏览打卡】进度...", "edge_browse")
    dash = inspector._parse_dashboard()
    edge_tile = (dash.get("activities") or {}).get("edgeBrowse")

    if not edge_tile:
        logger.info("当前账号仪表盘未包含【Microsoft Edge 30分钟浏览】卡片，跳过。", "edge_browse")
        return {"available": False, "completed": True, "current_min": 0, "target_min": 30}

    cur_min = edge_tile["current"]
    tgt_min = edge_tile["target"]

    if cur_min >= tgt_min:
        logger.success(f"Edge 浏览打卡已达标 ({cur_min}/{tgt_min} 分钟)，跳过。", "edge_browse")
        return {"available": True, "completed": True, "current_min": cur_min, "target_min": tgt_min}

    needed = max(1, tgt_min - cur_min)
    max_wait_min = min(50, max(20, needed + max_extra_minutes))
    logger.info(
        f"当前 Edge 浏览进度: {cur_min}/{tgt_min} 分钟，预计还需 {needed} 分钟 (最长等待 {max_wait_min} 分钟)。",
        "edge_browse",
    )

    # Keep Edge unminimized only when running in non-headless window mode
    is_headless = bool(getattr(driver, "capabilities", {}).get("ms:edgeOptions", {}).get("args", []) and "--headless=new" in getattr(driver, "capabilities", {}).get("ms:edgeOptions", {}).get("args", []))
    if not is_headless:
        send_browser_to_background(driver)

    # Trigger official streak activation beacons
    for act_url in (EDGE_STREAK_LAUNCH_URL, BING_STREAK_ACTIVATE_URL):
        try:
            driver.get(act_url)
            time.sleep(3.0)
        except Exception:
            pass

    browse_tab = driver.current_window_handle
    driver.execute_script("window.open('about:blank', '_blank');")
    time.sleep(0.8)
    check_tab = [w for w in driver.window_handles if w != browse_tab][0]
    driver.switch_to.window(browse_tab)

    urls = list(BROWSE_URLS)
    random.shuffle(urls)
    idx = 0
    driver.get(urls[0])
    wait_for_document_ready(driver, 12)

    start_ts = time.time()
    last_check_ts = start_ts
    last_nav_ts = start_ts
    last_progress_min = cur_min
    stall_count = 0

    try:
        while not (stop_event and stop_event.is_set()):
            elapsed_min = (time.time() - start_ts) / 60.0
            if elapsed_min >= max_wait_min:
                logger.warn(f"已达最大等待时长 ({max_wait_min} 分钟)，执行最终进度核验...", "edge_browse")
                break

            # Simulate natural reading & micro-focus
            simulate_scroll(driver, steps=random.randint(2, 3), stop_event=stop_event)
            try:
                driver.execute_script(
                    "window.dispatchEvent(new Event('focus')); document.dispatchEvent(new Event('visibilitychange'));"
                )
            except Exception:
                pass

            # Sleep ~22s in small increments so stop_event reacts immediately
            for _ in range(44):
                if stop_event and stop_event.is_set():
                    break
                time.sleep(0.5)
            if stop_event and stop_event.is_set():
                break

            # Switch article/page every ~130 seconds
            if time.time() - last_nav_ts >= 130:
                last_nav_ts = time.time()
                idx += 1
                try:
                    driver.get(urls[idx % len(urls)])
                    wait_for_document_ready(driver, 12)
                except Exception:
                    pass

            # Check server-side progress every 5 minutes (300s)
            if time.time() - last_check_ts >= 300:
                last_check_ts = time.time()
                prog = _check_edge_progress(driver, inspector, browse_tab, check_tab)
                cur_min = prog.get("current", cur_min)
                tgt_min = prog.get("target", tgt_min)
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
                    logger.warn(f"Edge 浏览分钟数连续 {stall_count} 次未增长，正在重新激活遥测信标...", "edge_browse")
                    if stall_count >= 2:
                        for act_url in (EDGE_STREAK_LAUNCH_URL, BING_STREAK_ACTIVATE_URL):
                            try:
                                driver.get(act_url)
                                time.sleep(2.5)
                            except Exception:
                                pass
                        idx += 1
                        driver.get(urls[idx % len(urls)])
                else:
                    stall_count = 0
                last_progress_min = cur_min

        # Final check
        final_prog = _check_edge_progress(driver, inspector, browse_tab, check_tab)
        cur_min = final_prog.get("current", cur_min)
        tgt_min = final_prog.get("target", tgt_min)
        done = cur_min >= tgt_min
        if done:
            logger.success(f"最终 Edge 浏览进度: {cur_min}/{tgt_min} 分钟 (已完成)", "edge_browse")
        else:
            logger.warn(f"最终 Edge 浏览进度: {cur_min}/{tgt_min} 分钟 (未满 30 分钟)", "edge_browse")
        return {"available": True, "completed": done, "current_min": cur_min, "target_min": tgt_min}
    finally:
        try:
            driver.switch_to.window(check_tab)
            driver.close()
        except Exception:
            pass
        try:
            driver.switch_to.window(browse_tab)
        except Exception:
            if driver.window_handles:
                driver.switch_to.window(driver.window_handles[0])
