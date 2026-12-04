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


def _trigger_bing_search_offer_engagement(driver, stop_event=None):
    """
    For Bing SERP URL-offer tasks (e.g. REWARDSQUIZ_DailySet_UrlOffer / BTDSUOID),
    wake the Bing Rewards corner flyout and simulate an organic SERP click-through.
    """
    cur_url = (driver.current_url or "").lower()
    if "bing.com/search" not in cur_url:
        return

    simulate_scroll(driver, steps=2, stop_event=stop_event)
    try:
        # Wake Bing header Rewards widget (#id_rh_w / #id_rc / #id_rh)
        clicked_badge = driver.execute_script(
            """
            const badge = document.querySelector('#id_rh_w, #id_rc, a#id_rh');
            if (badge) { badge.click(); return true; }
            return false;
            """
        )
        if clicked_badge:
            human_sleep(1.5, 2.2, stop_event)
            driver.execute_script(
                "document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape'}));"
            )
    except Exception:
        pass

    if any(k in cur_url for k in ("urloffer", "btdsuoid", "rewardsquiz", "filters=")):
        search_tab = driver.current_window_handle
        try:
            res_url = driver.execute_script(
                """
                const a = document.querySelector('#b_results li.b_algo h2 a[href^="http"]');
                return a ? a.href : '';
                """
            )
            if res_url:
                before = set(driver.window_handles)
                driver.execute_script("window.open(arguments[0], '_blank');", res_url)
                human_sleep(2.2, 3.0, stop_event)
                for h in list(driver.window_handles):
                    if h not in before:
                        try:
                            driver.switch_to.window(h)
                            driver.close()
                        except Exception:
                            pass
                try:
                    driver.switch_to.window(search_tab)
                except Exception:
                    if driver.window_handles:
                        driver.switch_to.window(driver.window_handles[0])
        except Exception:
            try:
                driver.switch_to.window(search_tab)
            except Exception:
                pass


def solve_page_activities(driver, stop_event=None) -> str:
    """
    Detect and solve the active page's Rewards activity.
    Returns activity type handled: 'puzzle' | 'poll' | 'quiz' | 'this_or_that' | 'browse'.
    """
    human_sleep(2.2, 3.0, stop_event)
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

    # Wait briefly for delayed Bing Rewards overlays and re-check interactive widgets once
    cur_url = (driver.current_url or "").lower()
    if "bing.com/search" in cur_url:
        human_sleep(1.8, 2.5, stop_event)
        if stop_event and stop_event.is_set():
            return "stopped"
        if solve_poll(driver, stop_event):
            return "poll"
        if solve_quiz(driver, stop_event):
            return "quiz"
        if solve_this_or_that(driver, stop_event):
            return "this_or_that"
        _trigger_bing_search_offer_engagement(driver, stop_event)
        return "browse"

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


def _click_first_visible(driver, css_selector: str) -> bool:
    for el in driver.find_elements(By.CSS_SELECTOR, css_selector):
        try:
            if el.is_displayed():
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", el)
                driver.execute_script("arguments[0].click();", el)
                return True
        except Exception:
            continue
    return False


def solve_quiz(driver, stop_event=None) -> bool:
    """Solve classic Bing Rewards quizzes as well as BingQA (.btq_main) magazine quizzes."""
    answered = False
    try:
        if _click_first_visible(
            driver,
            "#rqStartQuiz, input[id*='StartQuiz'], input[value*='quiz'], input[value*='开始'], button[id*='StartQuiz']",
        ):
            human_sleep(1.4, 2.2, stop_event)

        option_selector = (
            "input[name='rqAnswerOption'], .rqOption:not(.wrongOption):not(.rqDisabled), "
            ".rq_button, .btOptionCard, div.wk_Circle, .wk_Option, div[id^='Option'], [data-option], "
            ".btq_quesP:not(.btq_hideCompulsary) .btq_opts a.acf-button-standard__link, "
            ".btq_opts a.acf-button-standard__link"
        )
        next_selector = (
            ".btq_viewRes a, .btq_viewRes button, "
            ".btq_nxtQues button, .btq_nxtQues a, "
            "#rqAnswerOptionNext, input[value*='Next'], input[value*='下一题'], button[id*='Next']"
        )

        for _ in range(24):
            if stop_event and stop_event.is_set():
                return answered

            options = driver.find_elements(By.CSS_SELECTOR, option_selector)
            visible = []
            for o in options:
                try:
                    if o.is_displayed():
                        visible.append(o)
                except Exception:
                    continue

            if not visible:
                if _click_first_visible(driver, next_selector):
                    answered = True
                    human_sleep(2.4, 3.4, stop_event)
                    continue
                summary_text = driver.execute_script(
                    "return ((document.querySelector('.rqHeader, #rqHeader, .c-heading, #quizCompleteContainer, .btq_main') || {}).innerText || '') "
                    "+ (document.querySelector('.btq_sumPromoLink') ? ' __btq_done__' : '');"
                )
                if any(kw in (summary_text or "").lower() for kw in ["完成", "恭喜", "congratulations", "earned", "你答对了", "__btq_done__"]):
                    answered = True
                    break
                break

            choice = random.choice(visible)
            is_link = (choice.tag_name or "").lower() == "a"
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", choice)
            driver.execute_script("arguments[0].click();", choice)
            answered = True
            wait_range = (2.6, 3.6) if is_link else (1.2, 2.0)
            human_sleep(wait_range[0], wait_range[1], stop_event)

        if answered:
            logger.success("已完成问答测验。", "solver")
        return answered
    except Exception as exc:
        logger.warn(f"问答测验执行中断: {exc}", "solver")
        return answered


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
