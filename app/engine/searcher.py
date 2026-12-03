# -*- coding: utf-8 -*-
"""
Bing PC Search engine with dynamic daily cap detection (15, 60, 90, etc.),
non-repeating queries, mini-batch progress verification, and cooldown detection.
"""

from __future__ import annotations

import math
import random
import time
import urllib.parse
from typing import Any, Dict

from app.engine.browser import human_sleep, simulate_scroll, wait_for_document_ready
from app.engine.inspector import RewardsInspector
from app.logger import logger
from data.keywords import SEARCH_KEYWORDS_EN, SEARCH_KEYWORDS_ZH


class BingSearcher:
    def __init__(self, driver, inspector: RewardsInspector):
        self.driver = driver
        self.inspector = inspector

    def perform_searches(
        self,
        min_delay: float = 8.0,
        max_delay: float = 13.0,
        stop_event=None,
    ) -> Dict[str, Any]:
        logger.info("正在从微软【积分明细】读取真实必应搜索额度...", "search")
        status = self.inspector.get_search_status_only()
        cur = status.current
        max_pts = status.max_points

        if status.source != "points_breakdown" or max_pts <= 0:
            logger.warn("未能从积分明细读取到必应搜索上限，暂跳过盲搜以免无效请求。", "search")
            return {"current": cur, "max": max_pts, "completed": False, "searches_run": 0, "cooldown": False}

        logger.info(f"微软官方实时搜索积分: {cur}/{max_pts} 分", "search")
        if cur >= max_pts:
            logger.success(f"今日必应搜索已达满额 ({cur}/{max_pts} 分)，无需重复搜索！", "search")
            return {"current": cur, "max": max_pts, "completed": True, "searches_run": 0, "cooldown": False}

        pool = list(SEARCH_KEYWORDS_ZH) + list(SEARCH_KEYWORDS_EN)
        random.shuffle(pool)
        pool_idx = 0

        total_run = 0
        no_gain_rounds = 0
        cooldown = False

        # Loop in small verified batches (max 5 rounds)
        for round_idx in range(6):
            if stop_event and stop_event.is_set():
                break
            remaining_pts = max_pts - cur
            if remaining_pts <= 0:
                break

            needed = max(1, math.ceil(remaining_pts / 3))
            # Use compact batch size (e.g., 5 for 15pt cap, up to 8 for 60pt cap)
            batch_size = min(needed, 8)
            logger.info(
                f"第 {round_idx + 1} 轮搜索: 距离满分还差 {remaining_pts} 分，计划执行 {batch_size} 次自然搜索...",
                "search",
            )

            for i in range(batch_size):
                if stop_event and stop_event.is_set():
                    break
                kw = pool[pool_idx % len(pool)]
                if pool_idx >= len(pool):
                    kw = f"{kw} {random.randint(2024, 2026)}"
                pool_idx += 1

                url = f"https://www.bing.com/search?q={urllib.parse.quote(kw)}&FORM=QBLH"
                logger.info(f"[{i + 1}/{batch_size}] 搜索: {kw}", "search")
                try:
                    self.driver.get(url)
                    wait_for_document_ready(self.driver, 12)
                    simulate_scroll(self.driver, steps=2, stop_event=stop_event)
                    human_sleep(min_delay, max_delay, stop_event)
                    total_run += 1
                except Exception as e:
                    logger.warn(f"搜索请求异常: {e}", "search")
                    human_sleep(2.5, 4.0, stop_event)

            # Re-check real progress from 积分明细
            prev_cur = cur
            new_status = self.inspector.get_search_status_only()
            if new_status.max_points > 0:
                cur = new_status.current
                max_pts = new_status.max_points
            logger.info(f"搜索后实时核验: {cur}/{max_pts} 分", "search")

            if cur >= max_pts:
                break
            if cur <= prev_cur:
                no_gain_rounds += 1
                if no_gain_rounds >= 2:
                    cooldown = True
                    logger.warn(
                        "检测到连续两轮搜索积分无增长（可能触发必应 15 分钟搜索冷却），已暂停搜索等待下个整点重试。",
                        "search",
                    )
                    break
            else:
                no_gain_rounds = 0

        done = max_pts > 0 and cur >= max_pts
        if done:
            logger.success(f"必应搜索已圆满达标: {cur}/{max_pts} 分 (本次执行 {total_run} 次)！", "search")
        return {
            "current": cur,
            "max": max_pts,
            "completed": done,
            "searches_run": total_run,
            "cooldown": cooldown,
        }
