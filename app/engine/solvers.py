# -*- coding: utf-8 -*-
"""
Activity solvers: Puzzle skip, Poll, Quiz, This-or-That, and human-like reading.
Prefers trusted native Selenium ActionChains/element clicks with human thinking pauses,
keeping JS click only as an explicit last-resort fallback.
"""

from __future__ import annotations

import random
import time

from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys

from app.engine.browser import (
    human_sleep,
    interruptible_sleep,
    native_click,
    simulate_scroll,
    wait_for_document_ready,
)
from app.logger import logger


def _trigger_bing_search_offer_engagement(driver, stop_event=None):
    """
    For Bing SERP URL-offer tasks (e.g. REWARDSQUIZ_DailySet_UrlOffer / BTDSUOID),
    wake the Bing Rewards corner flyout via native click and perform an organic SERP click-through.
    """
    cur_url = (driver.current_url or "").lower()
    if "bing.com/search" not in cur_url:
        return

    simulate_scroll(driver, steps=2, stop_event=stop_event)
    if stop_event and stop_event.is_set():
        return

    try:
        # Wake Bing header Rewards widget (#id_rh_w / #id_rc / a#id_rh) natively
        badge_el = None
        for sel in ("#id_rh_w", "#id_rc", "a#id_rh"):
            els = driver.find_elements(By.CSS_SELECTOR, sel)
            for el in els:
                try:
                    if el.is_displayed():
                        badge_el = el
                        break
                except Exception:
                    continue
            if badge_el is not None:
                break

        if badge_el is not None and native_click(driver, badge_el, pause_range=(0.2, 0.5), js_fallback=True, stop_event=stop_event):
            human_sleep(1.6, 2.8, stop_event)
            try:
                ActionChains(driver).send_keys(Keys.ESCAPE).perform()
            except Exception:
                pass
    except Exception:
        pass

    if stop_event and stop_event.is_set():
        return

    if any(k in cur_url for k in ("urloffer", "btdsuoid", "rewardsquiz", "filters=")):
        search_tab = driver.current_window_handle
        try:
            links = driver.find_elements(By.CSS_SELECTOR, "#b_results li.b_algo h2 a[href^='http']")
            visible_links = []
            for a in links[:5]:
                try:
                    if a.is_displayed():
                        visible_links.append(a)
                except Exception:
                    continue

            if visible_links:
                target_link = random.choice(visible_links[:3])
                before = set(driver.window_handles)
                before_url = driver.current_url or ""

                if native_click(driver, target_link, pause_range=(0.25, 0.55), js_fallback=True, stop_event=stop_event):
                    if human_sleep(1.2, 2.0, stop_event):
                        return
                    new_handles = [h for h in driver.window_handles if h not in before]
                    if new_handles:
                        try:
                            driver.switch_to.window(new_handles[0])
                            wait_for_document_ready(driver, 10, stop_event=stop_event)
                            if not (stop_event and stop_event.is_set()):
                                simulate_scroll(driver, steps=random.randint(1, 2), stop_event=stop_event)
                            if not (stop_event and stop_event.is_set()):
                                human_sleep(3.5, 6.5, stop_event)
                        finally:
                            if not (stop_event and stop_event.is_set()):
                                try:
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
                                    pass
                    elif (driver.current_url or "") != before_url:
                        try:
                            wait_for_document_ready(driver, 10, stop_event=stop_event)
                            if not (stop_event and stop_event.is_set()):
                                simulate_scroll(driver, steps=random.randint(1, 2), stop_event=stop_event)
                            if not (stop_event and stop_event.is_set()):
                                human_sleep(3.5, 6.5, stop_event)
                        finally:
                            if not (stop_event and stop_event.is_set()):
                                try:
                                    driver.back()
                                    wait_for_document_ready(driver, 10, stop_event=stop_event)
                                except Exception:
                                    pass
        except Exception:
            if not (stop_event and stop_event.is_set()):
                try:
                    driver.switch_to.window(search_tab)
                except Exception:
                    pass


def solve_page_activities(driver, stop_event=None) -> str:
    """
    Detect and solve the active page's Rewards activity.
    Returns activity type handled: 'puzzle' | 'poll' | 'quiz' | 'this_or_that' | 'browse' | 'stopped'.
    """
    if human_sleep(2.2, 3.6, stop_event):
        return "stopped"

    try:
        if solve_puzzle(driver, stop_event):
            return "stopped" if (stop_event and stop_event.is_set()) else "puzzle"
        if stop_event and stop_event.is_set():
            return "stopped"
        if solve_poll(driver, stop_event):
            return "stopped" if (stop_event and stop_event.is_set()) else "poll"
        if stop_event and stop_event.is_set():
            return "stopped"
        if solve_quiz(driver, stop_event):
            return "stopped" if (stop_event and stop_event.is_set()) else "quiz"
        if stop_event and stop_event.is_set():
            return "stopped"
        if solve_this_or_that(driver, stop_event):
            return "stopped" if (stop_event and stop_event.is_set()) else "this_or_that"
        if stop_event and stop_event.is_set():
            return "stopped"

        # Wait briefly for delayed Bing Rewards overlays and re-check interactive widgets once
        cur_url = (driver.current_url or "").lower()
        if "bing.com/search" in cur_url:
            if human_sleep(1.8, 3.0, stop_event):
                return "stopped"
            if solve_poll(driver, stop_event):
                return "stopped" if (stop_event and stop_event.is_set()) else "poll"
            if stop_event and stop_event.is_set():
                return "stopped"
            if solve_quiz(driver, stop_event):
                return "stopped" if (stop_event and stop_event.is_set()) else "quiz"
            if stop_event and stop_event.is_set():
                return "stopped"
            if solve_this_or_that(driver, stop_event):
                return "stopped" if (stop_event and stop_event.is_set()) else "this_or_that"
            if stop_event and stop_event.is_set():
                return "stopped"
            _trigger_bing_search_offer_engagement(driver, stop_event)
            return "stopped" if (stop_event and stop_event.is_set()) else "browse"

        simulate_scroll(driver, steps=3, stop_event=stop_event)
        if human_sleep(4.0, 6.5, stop_event):
            return "stopped"
        return "browse"
    except Exception:
        if stop_event and stop_event.is_set():
            return "stopped"
        raise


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
        human_sleep(1.2, 2.5, stop_event)
        if stop_event and stop_event.is_set():
            return False

        skip_el = None
        for sel in ("#skipPuzzle", ".skipPuzzle", "[class*='skip-puzzle' i]", "a[href*='spotlightPageUrl']"):
            try:
                for el in driver.find_elements(By.CSS_SELECTOR, sel):
                    if el.is_displayed():
                        skip_el = el
                        break
            except Exception:
                continue
            if skip_el is not None:
                break

        if skip_el is None:
            skip_el = driver.execute_script(
                """
                const all = Array.from(document.querySelectorAll("a, button, div, span"));
                const btn = all.find(e => /跳过拼图|Skip puzzle/i.test(e.innerText || '') && e.children.length <= 1);
                return btn ? (btn.closest("a, button, div.skipPuzzle") || btn) : null;
                """
            )

        skipped = native_click(driver, skip_el, pause_range=(0.25, 0.6), js_fallback=True, stop_event=stop_event)
        if skipped:
            for _ in range(10):
                if stop_event and stop_event.is_set():
                    return True
                if interruptible_sleep(1.0, stop_event):
                    return True
                cur = (driver.current_url or "").lower()
                if "imagepuzzle" not in cur and ("spotlight" in cur or "search" in cur):
                    break
            if human_sleep(1.4, 2.4, stop_event):
                return True
            simulate_scroll(driver, steps=2, stop_event=stop_event)
            if human_sleep(3.0, 5.0, stop_event):
                return True
            logger.success("拼图任务已自动跳过并完成停留。", "solver")
            return True
    except Exception as e:
        if stop_event and stop_event.is_set():
            return False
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
            # Human reading/thinking pause before voting
            human_sleep(1.5, 3.2, stop_event)
            if stop_event and stop_event.is_set():
                return False
            choice = random.choice(visible[:2])
            if native_click(driver, choice, pause_range=(0.25, 0.6), js_fallback=True, stop_event=stop_event):
                human_sleep(2.5, 4.2, stop_event)
                logger.success("已完成每日投票。", "solver")
                return True
    except Exception:
        pass
    return False


def _click_first_visible(driver, css_selector: str, stop_event=None) -> bool:
    for el in driver.find_elements(By.CSS_SELECTOR, css_selector):
        try:
            if el.is_displayed():
                if native_click(driver, el, pause_range=(0.2, 0.5), js_fallback=True, stop_event=stop_event):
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
            stop_event=stop_event,
        ):
            human_sleep(1.6, 2.8, stop_event)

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
                if _click_first_visible(driver, next_selector, stop_event=stop_event):
                    answered = True
                    human_sleep(2.4, 3.8, stop_event)
                    continue
                summary_text = driver.execute_script(
                    "return ((document.querySelector('.rqHeader, #rqHeader, .c-heading, #quizCompleteContainer, .btq_main') || {}).innerText || '') "
                    "+ (document.querySelector('.btq_sumPromoLink') ? ' __btq_done__' : '');"
                )
                if any(
                    kw in (summary_text or "").lower()
                    for kw in ["完成", "恭喜", "congratulations", "earned", "你答对了", "__btq_done__"]
                ):
                    answered = True
                    break
                break

            # Human thinking pause before picking an answer
            human_sleep(1.5, 3.4, stop_event)
            if stop_event and stop_event.is_set():
                return answered

            choice = random.choice(visible)
            is_link = (choice.tag_name or "").lower() == "a"
            if native_click(driver, choice, pause_range=(0.2, 0.5), js_fallback=True, stop_event=stop_event):
                answered = True
            wait_range = (2.6, 4.2) if is_link else (1.5, 2.8)
            human_sleep(wait_range[0], wait_range[1], stop_event)

        if answered and not (stop_event and stop_event.is_set()):
            logger.success("已完成问答测验。", "solver")
        return answered
    except Exception as exc:
        if stop_event and stop_event.is_set():
            return answered
        logger.warn(f"问答测验执行中断: {exc}", "solver")
        return answered


def solve_this_or_that(driver, stop_event=None) -> bool:
    try:
        cards = driver.find_elements(By.CSS_SELECTOR, ".btOptionCard, div[id^='btoption'], div[data-serpquery]")
        visible = [c for c in cards if c.is_displayed()]
        if len(visible) >= 2:
            # Human thinking pause before picking an option
            human_sleep(1.8, 3.5, stop_event)
            if stop_event and stop_event.is_set():
                return False
            choice = random.choice(visible[:2])
            if native_click(driver, choice, pause_range=(0.25, 0.55), js_fallback=True, stop_event=stop_event):
                human_sleep(2.5, 4.0, stop_event)
                logger.success("已完成二选一互动。", "solver")
                return True
    except Exception:
        pass
    return False
