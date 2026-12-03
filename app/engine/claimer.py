# -*- coding: utf-8 -*-
"""
Auto-claims pending claimable points (可领取积分) on /dashboard and verifies balance is cleared.
"""

from __future__ import annotations

import time
from typing import Any, Dict

from app.engine.browser import wait_for_document_ready
from app.engine.inspector import DASHBOARD_URL, RewardsInspector
from app.logger import logger


def claim_available_points(driver, inspector: RewardsInspector) -> Dict[str, Any]:
    logger.info("正在检查是否存在【可领取】待入账积分...", "claim")
    driver.get(DASHBOARD_URL)
    wait_for_document_ready(driver, 15)
    time.sleep(3.0)

    dash = inspector._parse_dashboard()
    pending_pts = dash.get("claimablePoints", 0)
    if pending_pts <= 0:
        logger.success("当前暂无待领取积分 (0)，跳过。", "claim")
        return {"claimed": 0, "remaining": 0}

    logger.info(f"发现 {pending_pts} 分待领取积分，正在打开领取抽屉...", "claim")
    driver.execute_script(
        r"""
        const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
        const target = btns.find(b => {
            const t = (b.innerText || '').replace(/\s+/g, ' ');
            return t.includes('可领取') && /\d+/.test(t) && b.children.length <= 5;
        });
        if (target) target.click();
        """
    )
    time.sleep(2.5)

    # Click all visible "领取积分" / "Claim" buttons inside drawer
    clicked_count = driver.execute_script(
        r"""
        let count = 0;
        const btns = Array.from(document.querySelectorAll('[role="dialog"] button, button'));
        for (const b of btns) {
            const t = (b.innerText || '').trim();
            if ((t.includes('领取积分') || /^Claim\b/i.test(t)) && !t.startsWith('0')) {
                b.scrollIntoView({block: 'center'});
                b.click();
                count++;
            }
        }
        return count;
        """
    ) or 0
    time.sleep(3.0)

    # Close drawer if open
    driver.execute_script(
        r"""
        const closeBtns = Array.from(document.querySelectorAll('[role="dialog"] button, button[aria-label="关闭"], button[aria-label="Close"]'));
        for (const b of closeBtns) {
            const t = (b.innerText || '').trim();
            const aria = (b.getAttribute('aria-label') || '').trim();
            if (t === '关闭' || t === '✕' || t === '×' || aria === '关闭' || aria === 'Close') {
                b.click();
                break;
            }
        }
        """
    )
    time.sleep(1.5)

    driver.get(DASHBOARD_URL)
    wait_for_document_ready(driver, 15)
    time.sleep(2.5)
    after = inspector._parse_dashboard()
    rem = after.get("claimablePoints", 0)
    if rem == 0:
        logger.success(f"待领取积分已全部入账！最新总积分: {after.get('totalPoints', 0)}", "claim")
    else:
        logger.warn(f"领取操作后仍显示 {rem} 分待领取（可能存在同期延迟）。", "claim")

    return {"claimed": max(0, pending_pts - rem), "remaining": rem, "clicked": clicked_count}
