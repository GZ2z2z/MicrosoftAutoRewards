# -*- coding: utf-8 -*-
"""
Activity solvers: Puzzle skip, Poll, Quiz, This-or-That, and human-like reading.
Prefers trusted native Selenium ActionChains/element clicks with human thinking pauses,
keeping JS click only as an explicit last-resort fallback.
"""

from __future__ import annotations

import random
import time
from typing import Optional

from selenium.common.exceptions import TimeoutException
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

DEFAULT_PAGE_LOAD_TIMEOUT = 45
EXTERNAL_LINK_PAGE_LOAD_TIMEOUT = 12
_UNSAFE_OFFER_HREF_TOKENS = (
    "rewards.bing.com",
    "bing.com/rewards",
    "/rewards/",
    "login.live.com",
    "login.microsoftonline.com",
    "account.microsoft.com",
    "/login",
    "/logout",
    "signout",
    "sign-out",
    "logoff",
    "fd/auth/signin",
    "fd/auth/signout",
)


def _wake_bing_rewards_badge(driver, stop_event=None) -> None:
    """Lightly wake the Bing header Rewards corner flyout (#id_rh_w / #id_rc / a#id_rh) to flush beacons."""
    try:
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


def _get_current_page_load_timeout(driver) -> float:
    """Read driver's current page_load timeout when available, falling back to DEFAULT_PAGE_LOAD_TIMEOUT (45s)."""
    try:
        timeouts = getattr(driver, "timeouts", None)
        if timeouts is not None:
            cur_pl = getattr(timeouts, "page_load", None)
            if isinstance(cur_pl, (int, float)) and cur_pl > 0:
                return float(cur_pl)
    except Exception:
        pass
    return float(DEFAULT_PAGE_LOAD_TIMEOUT)


def _stop_page_load_on_timeout(driver, context_label: str, exc: Exception) -> None:
    """Immediately stop a stalled external page load via window.stop() and log a clear warning."""
    logger.warn(
        f"{context_label}加载超时（>{EXTERNAL_LINK_PAGE_LOAD_TIMEOUT}s），已调用 window.stop() 立即止损: {exc}",
        "solver",
    )
    try:
        driver.execute_script("window.stop();")
    except Exception:
        pass


def _is_safe_serp_offer_link(el) -> bool:
    """Return True if a candidate SERP link is visible and does not navigate to auth/logout/rewards URLs."""
    try:
        if not el.is_displayed():
            return False
        href = (el.get_attribute("href") or "").strip().lower()
        if href:
            if href.startswith("#") or href.startswith("javascript:"):
                return False
            if any(tok in href for tok in _UNSAFE_OFFER_HREF_TOKENS):
                return False
        return True
    except Exception:
        return False


def _find_serp_offer_links(driver, stop_event=None, wait_timeout: float = 4.0) -> list:
    """
    Locate organic SERP links on Bing search offer pages.
    Polls briefly (up to ~4s) for standard `#b_results li.b_algo h2 a[href^='http']` results
    in headless Edge, then falls back to safe entity/carousel/related-search links if absent.
    """
    primary_sel = "#b_results li.b_algo h2 a[href^='http']"
    deadline = time.monotonic() + max(0.0, float(wait_timeout))
    while True:
        if stop_event and stop_event.is_set():
            return []
        visible_primary = []
        try:
            for a in driver.find_elements(By.CSS_SELECTOR, primary_sel)[:8]:
                if _is_safe_serp_offer_link(a):
                    visible_primary.append(a)
                    if len(visible_primary) >= 5:
                        break
        except Exception:
            pass
        if visible_primary:
            return visible_primary
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if interruptible_sleep(min(0.5, remaining), stop_event):
            return []

    fallback_selectors = (
        "#b_results .b_ans a[href^='http'], .b_entityTP a[href^='http'], #b_results a[href^='http']",
        "#b_results .b_rs a[href], .b_rs a[href]",
    )
    for sel in fallback_selectors:
        if stop_event and stop_event.is_set():
            return []
        visible_fallback = []
        try:
            for a in driver.find_elements(By.CSS_SELECTOR, sel)[:12]:
                if _is_safe_serp_offer_link(a):
                    visible_fallback.append(a)
                    if len(visible_fallback) >= 5:
                        break
        except Exception:
            continue
        if visible_fallback:
            return visible_fallback
    return []


def _wait_external_page_safely(driver, timeout: float = 10.0, stop_event=None) -> bool:
    """
    Wait briefly for an external offer link page to become interactive/complete.
    Allows Selenium's tightened page_load_timeout TimeoutException to surface immediately
    so stalled foreign sites are aborted with window.stop() instead of hanging for 45s.
    """
    try:
        state = driver.execute_script("return document.readyState;")
        if state in ("interactive", "complete"):
            return True
    except TimeoutException as exc:
        _stop_page_load_on_timeout(driver, "外链页面", exc)
        return False
    except Exception:
        if stop_event and stop_event.is_set():
            return False

    ready = wait_for_document_ready(driver, timeout=timeout, stop_event=stop_event)
    if not ready and not (stop_event and stop_event.is_set()):
        logger.warn(
            f"外链页面在 {int(round(timeout))}s 内未完成加载，已调用 window.stop() 立即止损。",
            "solver",
        )
        try:
            driver.execute_script("window.stop();")
        except Exception:
            pass
    return ready


def _trigger_bing_search_offer_engagement(driver, stop_event=None):
    """
    For Bing SERP URL-offer tasks (e.g. REWARDSQUIZ_DailySet_UrlOffer / BTDSUOID / RewardsDO / ML2G76),
    wake the Bing Rewards corner flyout via native click and perform an organic SERP click-through
    with tightened external page_load_timeout protection and post-return beacon focus activation.
    """
    cur_url = (driver.current_url or "").lower()
    if "bing.com/search" not in cur_url:
        return

    simulate_scroll(driver, steps=2, stop_event=stop_event)
    if stop_event and stop_event.is_set():
        return

    _wake_bing_rewards_badge(driver, stop_event=stop_event)

    if stop_event and stop_event.is_set():
        return

    offer_tokens = (
        "urloffer",
        "btdsuoid",
        "rewardsquiz",
        "filters=",
        "rewardsdo",
        "ocid=",
        "rnoreward=",
        "form=ml",
        "form=tg",
        "form=dset",
    )
    if any(k in cur_url for k in offer_tokens):
        search_tab = driver.current_window_handle
        prev_timeout = _get_current_page_load_timeout(driver)
        timeout_tightened = False
        did_interact = False
        before: set = set()
        try:
            visible_links = _find_serp_offer_links(driver, stop_event=stop_event, wait_timeout=4.0)
            if visible_links and not (stop_event and stop_event.is_set()):
                target_link = random.choice(visible_links[:3])
                before = set(driver.window_handles)
                before_url = driver.current_url or ""

                try:
                    driver.set_page_load_timeout(EXTERNAL_LINK_PAGE_LOAD_TIMEOUT)
                    timeout_tightened = True
                except Exception:
                    pass

                clicked = False
                try:
                    clicked = native_click(
                        driver,
                        target_link,
                        pause_range=(0.25, 0.55),
                        js_fallback=True,
                        stop_event=stop_event,
                    )
                except TimeoutException as exc:
                    _stop_page_load_on_timeout(driver, "外链点击导航", exc)
                    clicked = True

                if clicked:
                    did_interact = True
                    if human_sleep(1.2, 2.0, stop_event):
                        return
                    new_handles = [h for h in driver.window_handles if h not in before]
                    if new_handles:
                        try:
                            driver.switch_to.window(new_handles[0])
                            ready = _wait_external_page_safely(driver, timeout=10.0, stop_event=stop_event)
                            if ready and not (stop_event and stop_event.is_set()):
                                simulate_scroll(driver, steps=random.randint(1, 2), stop_event=stop_event)
                            if ready and not (stop_event and stop_event.is_set()):
                                human_sleep(3.5, 6.5, stop_event)
                        except TimeoutException as exc:
                            _stop_page_load_on_timeout(driver, "外链新标签页", exc)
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
                            ready = _wait_external_page_safely(driver, timeout=10.0, stop_event=stop_event)
                            if ready and not (stop_event and stop_event.is_set()):
                                simulate_scroll(driver, steps=random.randint(1, 2), stop_event=stop_event)
                            if ready and not (stop_event and stop_event.is_set()):
                                human_sleep(3.5, 6.5, stop_event)
                        except TimeoutException as exc:
                            _stop_page_load_on_timeout(driver, "外链同标签页", exc)
                        finally:
                            if not (stop_event and stop_event.is_set()):
                                try:
                                    driver.back()
                                    wait_for_document_ready(driver, 10, stop_event=stop_event)
                                except TimeoutException as exc:
                                    _stop_page_load_on_timeout(driver, "返回必应搜索页", exc)
                                except Exception:
                                    pass
        except TimeoutException as exc:
            _stop_page_load_on_timeout(driver, "搜索活动外链交互", exc)
            if not (stop_event and stop_event.is_set()):
                try:
                    for h in list(driver.window_handles):
                        if before and h not in before:
                            try:
                                driver.switch_to.window(h)
                                driver.close()
                            except Exception:
                                pass
                    driver.switch_to.window(search_tab)
                except Exception:
                    pass
        except Exception:
            if not (stop_event and stop_event.is_set()):
                try:
                    driver.switch_to.window(search_tab)
                except Exception:
                    pass
        finally:
            if timeout_tightened:
                try:
                    driver.set_page_load_timeout(prev_timeout)
                except Exception:
                    pass

        if did_interact and not (stop_event and stop_event.is_set()):
            try:
                driver.execute_script("try { window.focus(); } catch (e) {}")
            except Exception:
                pass
            simulate_scroll(driver, steps=1, stop_event=stop_event)
            human_sleep(0.8, 1.6, stop_event)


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


def _is_multi_question_quiz_page(driver) -> bool:
    """Return True if the page displays a multi-question Quiz or This-or-That rather than a 1-click Daily Poll."""
    try:
        return bool(
            driver.execute_script(
                r"""
                const vis = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
                if (vis(document.querySelector('#rqStartQuiz, #rqHeaderCredits, .btq_main, .btq_quesP'))) {
                    return true;
                }
                if (document.querySelectorAll('div[data-serpquery]').length >= 2) {
                    return true;
                }
                const hdrs = Array.from(document.querySelectorAll('#rqHeader, .rqHeader, .bt_qHeader, .wk_Header, .bt_queText, .rqQuestion'));
                for (const h of hdrs) {
                    if (!vis(h)) continue;
                    const t = (h.innerText || '').trim();
                    if (/\b\d+\s*(?:\/|of)\s*(?:[3-9]|10|30|40|50)\b/i.test(t) || /this\s+or\s+that|二选一/i.test(t)) {
                        return true;
                    }
                }
                return false;
                """
            )
        )
    except Exception:
        return False


def solve_poll(driver, stop_event=None) -> bool:
    try:
        if _is_multi_question_quiz_page(driver):
            return False

        poll_cards = driver.find_elements(
            By.CSS_SELECTOR,
            "div[id^='btoption'], #btoption0, #btoption1, .btOptionCard, .bt_Option",
        )
        visible = []
        for c in poll_cards:
            try:
                if c.is_displayed():
                    visible.append(c)
            except Exception:
                continue
        if visible:
            # Human reading/thinking pause before voting
            human_sleep(1.5, 3.2, stop_event)
            if stop_event and stop_event.is_set():
                return False
            choice = random.choice(visible[:2])
            if native_click(driver, choice, pause_range=(0.25, 0.6), js_fallback=True, stop_event=stop_event):
                if human_sleep(2.5, 4.2, stop_event):
                    return True
                logger.success("已完成每日投票。", "solver")
                return True
    except Exception:
        pass
    return False


def _click_first_visible(driver, css_selector: str, stop_event=None) -> bool:
    for el in driver.find_elements(By.CSS_SELECTOR, css_selector):
        try:
            if not el.is_displayed():
                continue
            if el.get_attribute("disabled") or el.get_attribute("aria-disabled") == "true":
                continue
            if native_click(driver, el, pause_range=(0.2, 0.5), js_fallback=True, stop_event=stop_event):
                return True
        except Exception:
            continue
    return False


def _click_btq_next_or_results_by_text(driver, stop_event=None) -> bool:
    """Fallback inside .btq_main to locate visible '下一题' / '查看结果' / 'Next' buttons by text."""
    try:
        btn = driver.execute_script(
            r"""
            const root = document.querySelector('.btq_main');
            if (!root) return null;
            const els = Array.from(root.querySelectorAll('a, button, [role="button"]'));
            for (const el of els) {
                const vis = !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
                if (!vis) continue;
                if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
                const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
                if (/^(下一题|查看结果|查看分数|结果|next\s*question|view\s*results?|see\s*results?|finish)$/i.test(t)) {
                    return el;
                }
            }
            return null;
            """
        )
        if btn is not None:
            return native_click(driver, btn, pause_range=(0.2, 0.5), js_fallback=True, stop_event=stop_event)
    except Exception:
        pass
    return False


def _find_visible_quiz_options(driver) -> list:
    """
    Collect visible, enabled quiz answer options.
    Scopes BingQA (.btq_main) options strictly to the active .btq_quesP container
    when present so answered/hidden questions are never re-clicked.
    """
    classic_selector = (
        "input[name='rqAnswerOption'], .rqOption:not(.wrongOption):not(.rqDisabled), "
        ".rq_button, .btOptionCard, div.wk_Circle, .wk_Option, div[id^='Option'], [data-option]"
    )
    active_btq_selector = (
        ".btq_quesP:not(.btq_hideCompulsary) .btq_opts a.acf-button-standard__link, "
        ".btq_quesP:not(.btq_hideCompulsary) .btq_opts button"
    )
    generic_btq_selector = ".btq_opts a.acf-button-standard__link, .btq_opts button"

    candidates = []
    try:
        has_btq_ques = bool(driver.find_elements(By.CSS_SELECTOR, ".btq_quesP"))
    except Exception:
        has_btq_ques = False

    if has_btq_ques:
        candidates.extend(driver.find_elements(By.CSS_SELECTOR, active_btq_selector))
    else:
        candidates.extend(driver.find_elements(By.CSS_SELECTOR, classic_selector))
        candidates.extend(driver.find_elements(By.CSS_SELECTOR, generic_btq_selector))

    if has_btq_ques and not candidates:
        candidates.extend(driver.find_elements(By.CSS_SELECTOR, classic_selector))

    visible = []
    seen = set()
    for o in candidates:
        try:
            if not o.is_displayed():
                continue
            if o.get_attribute("disabled") or o.get_attribute("aria-disabled") == "true":
                continue
            cls = (o.get_attribute("class") or "").lower()
            if any(bad in cls for bad in ("wrongoption", "rqdisabled", "btq_optsel", "btq_correct", "btq_wrong")):
                continue
            oid = getattr(o, "id", None) or id(o)
            if oid not in seen:
                seen.add(oid)
                visible.append(o)
        except Exception:
            continue
    return visible


def _get_quiz_question_fingerprint(driver) -> str:
    """Read visible question text / progress counter to detect auto-advancing classic quiz transitions."""
    try:
        res = driver.execute_script(
            r"""
            const vis = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));
            const parts = [];
            for (const sel of [
                '#rqHeaderCredits',
                '.rqQuestion',
                '.rq_question',
                '.bt_queText',
                '.btq_quesP:not(.btq_hideCompulsary) .btq_ques',
                '.btq_quesP:not(.btq_hideCompulsary) h2',
                '.btq_quesP:not(.btq_hideCompulsary) h3'
            ]) {
                const el = document.querySelector(sel);
                if (vis(el)) {
                    const txt = (el.innerText || '').replace(/\s+/g, ' ').trim();
                    if (txt) parts.push(txt);
                }
            }
            return parts.join(' | ');
            """
        )
        return str(res or "").strip()
    except Exception:
        return ""


def _option_signature(opt) -> tuple:
    """
    Build a rich per-option signature that distinguishes classic Bing <input name='rqAnswerOption'>
    elements across auto-advancing questions (where tag_name='input', .text='', and id='rqAnswerOption0..3'
    stay identical while value / data-option / aria-label change!).
    """
    try:
        return (
            (opt.tag_name or "").lower(),
            (opt.text or "").strip(),
            (opt.get_attribute("id") or "").strip(),
            (opt.get_attribute("value") or "").strip(),
            (opt.get_attribute("data-option") or "").strip(),
            (opt.get_attribute("aria-label") or "").strip(),
        )
    except Exception:
        return (id(opt),)


def solve_quiz(driver, stop_event=None) -> bool:
    """Solve classic Bing Rewards quizzes as well as BingQA (.btq_main) magazine quizzes."""
    answered = False
    try:
        if _click_first_visible(
            driver,
            "#rqStartQuiz, input[id*='StartQuiz'], input[value*='quiz'], input[value*='开始'], "
            "button[id*='StartQuiz'], .btq_startBtn a, .btq_startBtn button",
            stop_event=stop_event,
        ):
            human_sleep(1.6, 2.8, stop_event)

        next_selector = (
            ".btq_viewRes a, .btq_viewRes button, "
            ".btq_nxtQues button, .btq_nxtQues a, "
            "#rqAnswerOptionNext, input[value*='Next'], input[value*='下一题'], button[id*='Next']"
        )

        tried_sigs = set()
        last_q_fp = ""
        last_opt_sigs: Optional[frozenset] = None

        for _ in range(28):
            if stop_event and stop_event.is_set():
                return answered

            # 1. Always check "Next question / View results" FIRST: on BingQA (.btq_main),
            # answer options remain visible after answering while .btq_nxtQues / .btq_viewRes appears!
            if _click_first_visible(driver, next_selector, stop_event=stop_event) or _click_btq_next_or_results_by_text(
                driver, stop_event=stop_event
            ):
                answered = True
                tried_sigs.clear()
                last_q_fp = ""
                last_opt_sigs = None
                human_sleep(2.4, 3.8, stop_event)
                continue

            # 2. Check if quiz completion summary is already displayed
            summary_text = driver.execute_script(
                "const vis = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));"
                "const doneEl = document.querySelector('#quizCompleteContainer, .btq_sumPromoLink');"
                "if (vis(doneEl)) return '__quiz_done__';"
                "const hdr = document.querySelector('.rqHeader, #rqHeader, .c-heading, .btq_sumHdr, .btq_main');"
                "return (hdr && vis(hdr)) ? (hdr.innerText || '') : '';"
            )
            if "__quiz_done__" in (summary_text or ""):
                answered = True
                break

            # 3. Detect in-place auto-advancing question transitions (classic Bing quizzes reuse
            # rqAnswerOption0..3 without any Next button) and clear tried_sigs accordingly.
            cur_q_fp = _get_quiz_question_fingerprint(driver)
            if cur_q_fp and last_q_fp and cur_q_fp != last_q_fp:
                tried_sigs.clear()
            if cur_q_fp:
                last_q_fp = cur_q_fp

            visible = _find_visible_quiz_options(driver)
            sig_pairs = [(o, _option_signature(o)) for o in visible]
            cur_opt_sigs = frozenset(sig for _, sig in sig_pairs)
            if last_opt_sigs is not None and cur_opt_sigs and cur_opt_sigs.isdisjoint(last_opt_sigs):
                tried_sigs.clear()
            if cur_opt_sigs:
                last_opt_sigs = cur_opt_sigs

            fresh_visible = [(o, sig) for o, sig in sig_pairs if sig not in tried_sigs]

            if not fresh_visible:
                if any(
                    kw in (summary_text or "").lower()
                    for kw in ["完成", "恭喜", "congratulations", "earned", "你答对了", "__quiz_done__"]
                ):
                    answered = True
                break

            # Human thinking pause before picking an answer
            human_sleep(1.5, 3.4, stop_event)
            if stop_event and stop_event.is_set():
                return answered

            choice, sig = random.choice(fresh_visible)
            is_link = (choice.tag_name or "").lower() == "a"
            if native_click(driver, choice, pause_range=(0.2, 0.5), js_fallback=True, stop_event=stop_event):
                answered = True
                tried_sigs.add(sig)
            wait_range = (2.4, 3.8) if is_link else (1.5, 2.8)
            human_sleep(wait_range[0], wait_range[1], stop_event)

        if answered and not (stop_event and stop_event.is_set()):
            if "bing.com/search" in (driver.current_url or "").lower():
                _wake_bing_rewards_badge(driver, stop_event=stop_event)
            logger.success("已完成问答测验。", "solver")
        return answered
    except Exception as exc:
        if stop_event and stop_event.is_set():
            return answered
        logger.warn(f"问答测验执行中断: {exc}", "solver")
        return answered


def solve_this_or_that(driver, stop_event=None) -> bool:
    """Solve multi-question This-or-That (二选一) quizzes across all questions (typically 10)."""
    answered = False
    try:
        if _click_first_visible(
            driver,
            "#rqStartQuiz, input[id*='StartQuiz'], button[id*='StartQuiz']",
            stop_event=stop_event,
        ):
            human_sleep(1.6, 2.8, stop_event)

        prev_round_sigs: Optional[frozenset] = None
        stalled_rounds = 0

        for _ in range(12):
            if stop_event and stop_event.is_set():
                return answered

            done_flag = driver.execute_script(
                "const vis = (el) => !!(el && (el.offsetWidth || el.offsetHeight || el.getClientRects().length));"
                "return vis(document.querySelector('#quizCompleteContainer'));"
            )
            if done_flag:
                answered = True
                break

            cards = driver.find_elements(By.CSS_SELECTOR, ".btOptionCard, div[id^='btoption'], div[data-serpquery]")
            visible = []
            for c in cards:
                try:
                    if c.is_displayed():
                        visible.append(c)
                except Exception:
                    continue

            if len(visible) < 2:
                break

            cur_sigs = frozenset(_option_signature(c) for c in visible[:2])
            if prev_round_sigs is not None and cur_sigs == prev_round_sigs:
                stalled_rounds += 1
                if stalled_rounds >= 2:
                    break
            else:
                stalled_rounds = 0
            prev_round_sigs = cur_sigs

            # Human thinking pause before picking an option
            human_sleep(1.8, 3.5, stop_event)
            if stop_event and stop_event.is_set():
                return answered
            choice = random.choice(visible[:2])
            if native_click(driver, choice, pause_range=(0.25, 0.55), js_fallback=True, stop_event=stop_event):
                answered = True
                if human_sleep(2.5, 4.0, stop_event):
                    return answered
            else:
                break

        if answered and not (stop_event and stop_event.is_set()):
            if "bing.com/search" in (driver.current_url or "").lower():
                _wake_bing_rewards_badge(driver, stop_event=stop_event)
            logger.success("已完成二选一互动。", "solver")
        return answered
    except Exception:
        return answered
