# -*- coding: utf-8 -*-
"""
Activity solvers: Puzzle skip, Poll, Quiz, This-or-That, and human-like reading.
"""

from __future__ import annotations

import random
import time

from selenium.webdriver.common.by import By

from app.engine.browser import human_sleep, simulate_scroll
from app.logger import logger


def solve_page_activities(driver, stop_event=None) -> str:
    """
    Detect and solve the active page's Rewards activity.
    Returns activity type handled: 'puzzle' | 'poll' | 'quiz' | 'this_or_that' | 'browse'.
    """
    human_sleep(2.0, 2.8, stop_event)
    if stop_event and stop_event.is_set():
        return "stopped"

    if solve_puzzle(driver, stop_event):
        return "puzzle"
    if solve_poll(driver, stop_event):
        return "poll"
    if solve_quiz(driver, stop_event):
        return "quiz"
    if solve_this_or_that(driver, stop_event):
        return "this_or_that"

    simulate_scroll(driver, steps=3, stop_event=stop_event)
    human_sleep(4.0, 6.0, stop_event)
    return "browse"


def solve_puzzle(driver, stop_event=None) -> bool:
    try:
        cur_url = (driver.current_url or "").lower()
        has_puzzle = "imagepuzzle" in cur_url or bool(
            driver.execute_script(
                "return !!(document.getElementById('skipPuzzle') || document.querySelector('.skipPuzzle, #tiles, #board'));"
            )
        )
        if not has_puzzle:
            return False

        logger.info("检测到拼图任务，正在触发【跳过拼图】...", "solver")
        skipped = driver.execute_script(
            """
            const skip = document.getElementById("skipPuzzle") ||
                         document.querySelector(".skipPuzzle, [class*='skip-puzzle' i], a[href*='spotlightPageUrl']");
            if (skip) { skip.click(); return true; }
            const all = Array.from(document.querySelectorAll("a, button, div, span"));
            const btn = all.find(e => /跳过拼图|Skip puzzle/i.test(e.innerText || '') && e.children.length <= 1);
            if (btn) { (btn.closest("a, button, div.skipPuzzle") || btn).click(); return true; }
            return false;
            """
        )
        if skipped:
            for _ in range(10):
                if stop_event and stop_event.is_set():
                    return True
                time.sleep(1.0)
                cur = (driver.current_url or "").lower()
                if "imagepuzzle" not in cur and ("spotlight" in cur or "search" in cur):
                    break
            time.sleep(1.5)
            simulate_scroll(driver, steps=2, stop_event=stop_event)
            human_sleep(3.0, 4.5, stop_event)
            logger.success("拼图任务已自动跳过并完成停留。", "solver")
            return True
    except Exception as e:
        logger.warn(f"拼图求解异常: {e}", "solver")
    return False


def solve_poll(driver, stop_event=None) -> bool:
    try:
        poll_cards = driver.find_elements(
            By.CSS_SELECTOR,
            "div[id^='btoption'], #btoption0, #btoption1, .btOptionCard, .bt_Option",
        )
        visible = [c for c in poll_cards if c.is_displayed()]
        if visible:
            choice = random.choice(visible[:2])
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", choice)
            time.sleep(0.6)
            driver.execute_script("arguments[0].click();", choice)
            human_sleep(2.5, 3.8, stop_event)
            logger.success("已完成每日投票。", "solver")
            return True
    except Exception:
        pass
    return False


def solve_quiz(driver, stop_event=None) -> bool:
    try:
        start_btns = driver.find_elements(
            By.CSS_SELECTOR,
            "#rqStartQuiz, input[id*='StartQuiz'], input[value*='quiz'], input[value*='开始'], button[id*='StartQuiz']",
        )
        for b in start_btns:
            if b.is_displayed():
                driver.execute_script("arguments[0].click();", b)
                human_sleep(1.4, 2.2, stop_event)
                break

        answered = False
        for _ in range(18):
            if stop_event and stop_event.is_set():
                return answered
            options = driver.find_elements(
                By.CSS_SELECTOR,
                "input[name='rqAnswerOption'], .rqOption:not(.wrongOption):not(.rqDisabled), .rq_button, .btOptionCard, [data-option]",
            )
            visible = [o for o in options if o.is_displayed()]
            if not visible:
                next_btns = driver.find_elements(
                    By.CSS_SELECTOR,
                    "#rqAnswerOptionNext, input[value*='Next'], input[value*='下一题'], button[id*='Next']",
                )
                next_vis = [nb for nb in next_btns if nb.is_displayed()]
                if next_vis:
                    driver.execute_script("arguments[0].click();", next_vis[0])
                    human_sleep(1.3, 2.2, stop_event)
                    continue
                header_text = driver.execute_script(
                    "return (document.querySelector('.rqHeader, #rqHeader, .c-heading, #quizCompleteContainer') || {}).innerText || '';"
                )
                if any(kw in (header_text or "").lower() for kw in ["完成", "恭喜", "congratulations", "earned"]):
                    return True
                break

            choice = random.choice(visible)
            driver.execute_script("arguments[0].click();", choice)
            answered = True
            human_sleep(1.2, 2.0, stop_event)

        if answered:
            logger.success("已完成问答测验。", "solver")
        return answered
    except Exception:
        pass
    return False


def solve_this_or_that(driver, stop_event=None) -> bool:
    try:
        cards = driver.find_elements(By.CSS_SELECTOR, ".btOptionCard, div[id^='btoption'], div[data-serpquery]")
        visible = [c for c in cards if c.is_displayed()]
        if len(visible) >= 2:
            choice = random.choice(visible[:2])
            driver.execute_script("arguments[0].click();", choice)
            human_sleep(2.5, 3.5, stop_event)
            logger.success("已完成二选一互动。", "solver")
            return True
    except Exception:
        pass
    return False
