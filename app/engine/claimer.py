# -*- coding: utf-8 -*-
"""
Auto-claims pending claimable points (可领取积分 / Claim points) on /dashboard
and verifies balance is cleared.
- Supports both Chinese ('可领取'/'领取积分') and English ('Claim') labels.
- Scopes claim button clicks strictly inside [role='dialog'].
- Prefers trusted native Selenium clicks over JS clicks.
- Accepts pre_claimable hint to skip pointless page reloads when 0.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from selenium.webdriver.common.by import By

from app.engine.browser import human_sleep, native_click, wait_for_document_ready
from app.engine.inspector import DASHBOARD_URL, RewardsInspector
from app.logger import logger

_CLAIM_OPEN_RE = re.compile(r"(可领取|\bclaim\b)", re.IGNORECASE)
_CLAIM_BTN_RE = re.compile(r"(领取积分|领取|^claim\b)", re.IGNORECASE)
_CLOSE_LABELS = {"关闭", "close", "✕", "×", "x"}


def _find_claim_drawer_trigger(driver):
    """Locate the dashboard button/badge that opens the claimable points drawer."""
    try:
        candidates = driver.find_elements(By.CSS_SELECTOR, "button, [role='button'], a[role='button']")
        for el in candidates:
            try:
                if not el.is_displayed():
                    continue
                txt = re.sub(r"\s+", " ", (el.text or "")).strip()
                if not txt or len(txt) > 50:
                    continue
                if not _CLAIM_OPEN_RE.search(txt):
                    continue
                nums = re.findall(r"\d+", txt)
                if not nums or all(int(n) == 0 for n in nums):
                    continue
                # Avoid clicking huge wrapper containers
                child_count = driver.execute_script("return arguments[0].children ? arguments[0].children.length : 0;", el)
                if int(child_count or 0) <= 5:
                    return el
            except Exception:
                continue
    except Exception:
        pass
    return None


def _find_dialog_claim_buttons(driver) -> List[Any]:
    """Strictly locate visible claim buttons INSIDE [role='dialog'] only."""
    found: List[Any] = []
    try:
        btns = driver.find_elements(By.CSS_SELECTOR, "[role='dialog'] button, [role='dialog'] [role='button']")
        for btn in btns:
            try:
                if not btn.is_displayed():
                    continue
                if btn.get_attribute("disabled") or btn.get_attribute("aria-disabled") == "true":
                    continue
                txt = re.sub(r"\s+", " ", (btn.text or "")).strip()
                if not txt or txt.startswith("0"):
                    continue
                if txt.lower() in _CLOSE_LABELS:
                    continue
                if _CLAIM_BTN_RE.search(txt):
                    found.append(btn)
            except Exception:
                continue
    except Exception:
        pass
    return found


def _close_claim_dialog(driver, stop_event=None) -> None:
    try:
        close_btns = driver.find_elements(
            By.CSS_SELECTOR,
            "[role='dialog'] button[aria-label='关闭'], [role='dialog'] button[aria-label='Close'], [role='dialog'] button",
        )
        for btn in close_btns:
            try:
                if not btn.is_displayed():
                    continue
                txt = (btn.text or "").strip().lower()
                aria = (btn.get_attribute("aria-label") or "").strip().lower()
                if txt in _CLOSE_LABELS or aria in ("关闭", "close"):
                    native_click(driver, btn, pause_range=(0.15, 0.35), js_fallback=True, stop_event=stop_event)
                    break
            except Exception:
                continue
    except Exception:
        pass


def claim_available_points(
    driver,
    inspector: RewardsInspector,
    pre_claimable: Optional[int] = None,
    stop_event=None,
) -> Dict[str, Any]:
    if stop_event and stop_event.is_set():
        logger.info("待领取积分检查已响应停止信号，跳过执行。", "claim")
        return {"claimed": 0, "remaining": pre_claimable or 0, "clicked": 0}

    if pre_claimable is not None and int(pre_claimable) <= 0:
        logger.success("起始快照显示待领取积分为 0，跳过领取检查。", "claim")
        return {"claimed": 0, "remaining": 0, "clicked": 0, "skipped": True}

    logger.info("正在检查是否存在【可领取】待入账积分...", "claim")
    pending_pts = int(pre_claimable or 0)
    clicked_count = 0
    try:
        if "rewards.bing.com/dashboard" not in (driver.current_url or "").lower():
            driver.get(DASHBOARD_URL)
            wait_for_document_ready(driver, 15, stop_event=stop_event)
            if human_sleep(2.4, 3.6, stop_event):
                return {"claimed": 0, "remaining": pending_pts, "clicked": 0}
        else:
            if human_sleep(1.0, 1.8, stop_event):
                return {"claimed": 0, "remaining": pending_pts, "clicked": 0}

        if stop_event and stop_event.is_set():
            return {"claimed": 0, "remaining": pending_pts, "clicked": 0}

        dash = inspector._parse_dashboard()
        pending_pts = int(dash.get("claimablePoints", 0) or 0)
        if pending_pts <= 0:
            logger.success("当前暂无待领取积分 (0)，跳过。", "claim")
            return {"claimed": 0, "remaining": 0, "clicked": 0}

        if stop_event and stop_event.is_set():
            return {"claimed": 0, "remaining": pending_pts, "clicked": 0}

        logger.info(f"发现 {pending_pts} 分待领取积分，正在打开领取抽屉...", "claim")
        trigger_btn = _find_claim_drawer_trigger(driver)
        if trigger_btn is not None:
            native_click(driver, trigger_btn, pause_range=(0.25, 0.55), js_fallback=True, stop_event=stop_event)
        else:
            logger.warn("未定位到【可领取/Claim】抽屉入口按钮，跳过本次领取。", "claim")
            return {"claimed": 0, "remaining": pending_pts, "clicked": 0}

        if human_sleep(2.0, 3.0, stop_event):
            return {"claimed": 0, "remaining": pending_pts, "clicked": 0}

        # Click all visible "领取积分" / "Claim" buttons strictly inside [role='dialog']
        for _ in range(8):
            if stop_event and stop_event.is_set():
                break
            claim_btns = _find_dialog_claim_buttons(driver)
            if not claim_btns:
                break
            progressed = False
            for btn in claim_btns:
                if stop_event and stop_event.is_set():
                    break
                if native_click(driver, btn, pause_range=(0.25, 0.6), js_fallback=True, stop_event=stop_event):
                    clicked_count += 1
                    progressed = True
                    if human_sleep(0.8, 1.6, stop_event):
                        break
            if not progressed or (stop_event and stop_event.is_set()):
                break
            # Re-check once in case dialog refreshed remaining items; avoid infinite loop on unchanged DOM
            if clicked_count >= len(claim_btns):
                break

        if stop_event and stop_event.is_set():
            logger.info("待领取积分操作已响应停止信号，安全退出。", "claim")
            return {"claimed": 0, "remaining": pending_pts, "clicked": clicked_count}

        if human_sleep(2.4, 3.4, stop_event):
            return {"claimed": 0, "remaining": pending_pts, "clicked": clicked_count}
        _close_claim_dialog(driver, stop_event=stop_event)
        if human_sleep(1.2, 2.0, stop_event):
            return {"claimed": 0, "remaining": pending_pts, "clicked": clicked_count}

        driver.get(DASHBOARD_URL)
        wait_for_document_ready(driver, 15, stop_event=stop_event)
        if human_sleep(2.0, 3.0, stop_event):
            return {"claimed": 0, "remaining": pending_pts, "clicked": clicked_count}
        after = inspector._parse_dashboard()
        rem = int(after.get("claimablePoints", 0) or 0)
        if rem == 0:
            logger.success(f"待领取积分已全部入账！最新总积分: {after.get('totalPoints', 0)}", "claim")
        else:
            logger.warn(f"领取操作后仍显示 {rem} 分待领取（可能存在同期延迟）。", "claim")

        return {"claimed": max(0, pending_pts - rem), "remaining": rem, "clicked": clicked_count}
    except Exception:
        if stop_event and stop_event.is_set():
            logger.info("待领取积分操作已响应停止信号并退出。", "claim")
            return {"claimed": 0, "remaining": pending_pts, "clicked": clicked_count}
        raise
