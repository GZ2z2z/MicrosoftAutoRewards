# -*- coding: utf-8 -*-
"""
Executes Daily Set (/dashboard) and Earn Daily Tasks + Punch Cards (/earn),
verifying each card actually transitions to completed status.
"""

from __future__ import annotations

import time
import urllib.parse
from typing import Any, Dict, List

from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.common.by import By

from app.engine.browser import human_sleep, simulate_scroll, wait_for_document_ready
from app.engine.inspector import DASHBOARD_URL, EARN_URL, RewardsInspector
from app.engine.solvers import solve_page_activities
from app.logger import logger
from app.models import CardTask


def _click_card_and_execute(driver, card: CardTask, return_url: str, stop_event=None, is_retry: bool = False) -> bool:
    if stop_event and stop_event.is_set():
        return False

    logger.info(f"正在执行任务: 【{card.title}】 (+{card.points} 分)", "daily")
    initial_window = driver.current_window_handle
    initial_windows = set(driver.window_handles)

    # Scroll target card into view and click via ActionChains / JS
    clicked = False
    try:
        links = driver.find_elements(By.CSS_SELECTOR, "a[href]")
        target_el = None
        card_url_tail = card.url.replace("https://rewards.bing.com", "") if card.url else ""
        for el in links:
            if not el.is_displayed():
                continue
            txt = (el.text or "").strip()
            href = (el.get_attribute("href") or "").strip()
            if (card.title and card.title != "每日活动" and card.title in txt) or (
                card.url and href and (href == card.url or (card_url_tail and href.endswith(card_url_tail)))
            ):
                target_el = el
                break
        if target_el is not None:
            driver.execute_script("arguments[0].scrollIntoView({behavior: 'smooth', block: 'center'});", target_el)
            time.sleep(0.6)
            try:
                ActionChains(driver).move_to_element(target_el).pause(0.2).click().perform()
            except Exception:
                driver.execute_script("arguments[0].click();", target_el)
            clicked = True
    except Exception:
        pass

    if not clicked and card.url:
        target_url = card.url
        logger.info(f"直接打开任务链接: {target_url[:80]}", "daily")
        driver.execute_script("window.open(arguments[0], '_blank');", target_url)

    time.sleep(3.5 if is_retry else 3.0)
    new_windows = set(driver.window_handles) - initial_windows

    if new_windows:
        tab = list(new_windows)[0]
        driver.switch_to.window(tab)
    elif return_url not in (driver.current_url or ""):
        pass
    elif card.url:
        driver.execute_script("window.open(arguments[0], '_blank');", card.url)
        time.sleep(2.5)
        new_windows = set(driver.window_handles) - initial_windows
        if new_windows:
            driver.switch_to.window(list(new_windows)[0])

    cur_url = (driver.current_url or "").lower()
    if card.is_punchcard or "/earn/quest/" in cur_url or "/punchcard/" in cur_url:
        _handle_punchcard(driver, stop_event=stop_event)
    else:
        solve_page_activities(driver, stop_event=stop_event)
        wait_low, wait_high = (10.5, 12.5) if is_retry else (7.5, 9.0)
        logger.info(f"保持前台视口 {int(round(wait_low))} 秒等待积分信标确认...", "daily")
        human_sleep(wait_low, wait_high, stop_event)

    # Close any extra tabs opened during execution and return to initial window
    for h in list(driver.window_handles):
        if h not in initial_windows:
            try:
                driver.switch_to.window(h)
                driver.close()
            except Exception:
                pass
    try:
        driver.switch_to.window(initial_window)
    except Exception:
        if driver.window_handles:
            driver.switch_to.window(driver.window_handles[0])
    if not new_windows:
        driver.get(return_url)
        wait_for_document_ready(driver, 15)

    time.sleep(2.0)
    return True


def _scan_punchcard_subtasks(driver) -> List[Dict[str, Any]]:
    return (
        driver.execute_script(
            r"""
            const results = [];
            const h3s = Array.from(document.querySelectorAll('h3'));
            for (const h3 of h3s) {
                const title = (h3.innerText || '').trim();
                if (!title) continue;
                // Walk up until we reach the individual subtask row (contains at most 1 h3)
                let row = h3.parentElement;
                for (let i = 0; i < 6; i++) {
                    if (!row || !row.parentElement) break;
                    if (row.parentElement.querySelectorAll('h3').length > 1) break;
                    row = row.parentElement;
                }
                if (!row) continue;

                const fullText = (row.innerText || '').replace(/\s+/g, ' ').trim();
                const isDone = row.innerHTML.includes('CheckMark') ||
                               row.innerHTML.includes('viewBox="0 0 7 6"') ||
                               /(?:^|\s)已完成(?:\s|$)|(?:^|\s)Completed(?:\s|$)/i.test(fullText);

                const cta = row.querySelector("a[href], button, [role='link']");
                const ctaText = cta ? (cta.innerText || '').trim() : '';
                const ctaHref = cta ? (cta.href || cta.getAttribute('href') || '') : '';
                const ctaDisabled = cta ? (
                    cta.getAttribute('aria-disabled') === 'true' ||
                    cta.getAttribute('data-disabled') === 'true' ||
                    Boolean(cta.disabled)
                ) : true;

                const combined = `${title} ${fullText} ${ctaText} ${ctaHref}`;
                let skipReason = '';
                if (/条款和条件|阅读更多|terms\s*(?:and|&)\s*conditions/i.test(combined)) {
                    skipReason = '条款说明非任务项';
                } else if (/立即安装|安装桌面奖励应用|安装.*应用|下载.*应用|ms-windows-store|bingapp\.microsoft\.com|\binstall\b|download\s*app/i.test(combined)) {
                    skipReason = '需安装桌面/移动应用';
                } else if (/设定目标|设定奖励目标|设置目标|set\s*a?\s*goal|兑换|购买|game\s*pass|邀请好友|推荐/i.test(combined)) {
                    skipReason = '需手动设定目标/兑换/推荐';
                } else if (/搜索\s*7\s*天|连续七天|连续\s*\d+\s*天|search.*\b\d+\s*days?|\d+\s*days?\s*in\s*a\s*row|for\s*\d+\s*days?/i.test(combined)) {
                    skipReason = '多日连续打卡子项';
                }

                results.push({ title, isDone, ctaText, ctaHref, ctaDisabled, skipReason });
            }
            return results;
            """
        )
        or []
    )


def _execute_punchcard_subtask(driver, title: str, cta_href: str, punch_window: str, stop_event=None):
    before = set(driver.window_handles)
    before_url = driver.current_url or ""

    # 1. Scroll CTA into view and perform real Selenium ActionChains click first
    clicked = False
    try:
        cta_el = driver.execute_script(
            r"""
            const target = arguments[0];
            const h3s = Array.from(document.querySelectorAll('h3'));
            for (const h3 of h3s) {
                if ((h3.innerText || '').trim() !== target) continue;
                let row = h3.parentElement;
                for (let i = 0; i < 6; i++) {
                    if (!row || !row.parentElement) break;
                    if (row.parentElement.querySelectorAll('h3').length > 1) break;
                    row = row.parentElement;
                }
                const cta = row ? row.querySelector("a[href], button, [role='link']") : null;
                if (cta) {
                    cta.scrollIntoView({behavior: 'smooth', block: 'center'});
                    return cta;
                }
            }
            return null;
            """,
            title,
        )
        if cta_el is not None:
            time.sleep(0.5)
            try:
                ActionChains(driver).move_to_element(cta_el).pause(0.25).click().perform()
                clicked = True
            except Exception:
                driver.execute_script(
                    """
                    const el = arguments[0];
                    const opts = { bubbles: true, cancelable: true, view: window };
                    el.dispatchEvent(new PointerEvent('pointerdown', opts));
                    el.dispatchEvent(new MouseEvent('mousedown', opts));
                    el.dispatchEvent(new PointerEvent('pointerup', opts));
                    el.dispatchEvent(new MouseEvent('mouseup', opts));
                    el.dispatchEvent(new MouseEvent('click', opts));
                    if (typeof el.click === 'function') el.click();
                    """,
                    cta_el,
                )
                clicked = True
    except Exception:
        pass

    time.sleep(3.0)
    new_ws = set(driver.window_handles) - before

    if not new_ws and (driver.current_url or "") == before_url and cta_href and cta_href.startswith("http"):
        logger.info(f"按钮未弹出新标签页，兜底打开链接: {cta_href[:80]}", "daily")
        driver.execute_script("window.open(arguments[0], '_blank');", cta_href)
        time.sleep(3.0)
        new_ws = set(driver.window_handles) - before

    if new_ws:
        driver.switch_to.window(list(new_ws)[0])
        solve_page_activities(driver, stop_event=stop_event)
        simulate_scroll(driver, steps=3, stop_event=stop_event)
        human_sleep(9.0, 11.0, stop_event)
        try:
            driver.close()
        except Exception:
            pass
        driver.switch_to.window(punch_window)
    elif (driver.current_url or "") != before_url:
        solve_page_activities(driver, stop_event=stop_event)
        simulate_scroll(driver, steps=3, stop_event=stop_event)
        human_sleep(9.0, 11.0, stop_event)
        driver.get(before_url)
        wait_for_document_ready(driver, 15)

    time.sleep(1.5)


def _handle_punchcard(driver, stop_event=None) -> int:
    logger.info("正在解析周期打卡任务详情页...", "daily")
    time.sleep(3.0)
    punch_window = driver.current_window_handle
    quest_url = driver.current_url

    subtasks = _scan_punchcard_subtasks(driver)
    for st in subtasks:
        if not st["isDone"] and not st["ctaDisabled"] and st.get("skipReason"):
            logger.info(f"跳过非单次网页子任务: 【{st['title']}】 ({st['skipReason']})", "daily")

    actionable = [
        s for s in subtasks
        if not s["isDone"] and not s["ctaDisabled"] and not s.get("skipReason") and (s["ctaHref"] or s["ctaText"])
    ]
    if not actionable:
        logger.info("周期任务暂无当前可执行的单次网页子项（已完成、冷却中或需多日/手动操作）。", "daily")
        return 0

    done_count = 0
    for st in actionable:
        if stop_event and stop_event.is_set():
            break
        title = st["title"]
        logger.info(f"执行周期子任务: 【{title}】 (点击【{st.get('ctaText') or '开始'}】)", "daily")
        _execute_punchcard_subtask(driver, title, st.get("ctaHref", ""), punch_window, stop_event=stop_event)

        # Refresh quest page and verify completion; retry once if still uncompleted
        driver.get(quest_url)
        wait_for_document_ready(driver, 15)
        time.sleep(3.0)
        latest = _scan_punchcard_subtasks(driver)
        matched = next((x for x in latest if x["title"] == title), None)
        if matched and matched.get("isDone"):
            logger.success(f"周期子任务【{title}】核验已完成！", "daily")
            done_count += 1
        elif matched and not matched.get("ctaDisabled"):
            logger.warn(f"周期子任务【{title}】刷新后仍未标记完成，正在重试一次真实点击...", "daily")
            _execute_punchcard_subtask(driver, title, matched.get("ctaHref", ""), punch_window, stop_event=stop_event)
            driver.get(quest_url)
            wait_for_document_ready(driver, 15)
            time.sleep(3.0)
            latest2 = _scan_punchcard_subtasks(driver)
            matched2 = next((x for x in latest2 if x["title"] == title), None)
            if matched2 and matched2.get("isDone"):
                logger.success(f"周期子任务【{title}】重试后核验已完成！", "daily")
                done_count += 1
            else:
                logger.warn(f"周期子任务【{title}】仍未打勾（可能需要额外交互或等待同步）。", "daily")

    return done_count


def run_daily_set(driver, inspector: RewardsInspector, stop_event=None) -> Dict[str, Any]:
    """Execute pending Daily Set (每日活动) cards on /dashboard."""
    logger.info("开始检查并执行【每日活动 (Daily Set)】...", "daily")
    dash = inspector._parse_dashboard()
    cards = [
        CardTask(
            title=c["title"],
            points=c.get("points", 0),
            category="daily_set",
            completed=bool(c.get("completed")),
            locked=bool(c.get("locked")),
            url=c.get("url", ""),
        )
        for c in (dash.get("dailySetCards") or [])
    ]
    pending = [c for c in cards if not c.completed and not c.locked]
    if not pending:
        logger.success(f"每日活动已全部完成 ({len(cards)}/{len(cards)})，跳过。", "daily")
        return {"total": len(cards), "executed": 0, "verified_done": len(cards)}

    logger.info(f"发现 {len(pending)} 项待完成每日活动。", "daily")
    executed = 0
    for card in pending:
        if stop_event and stop_event.is_set():
            break
        _click_card_and_execute(driver, card, DASHBOARD_URL, stop_event=stop_event)
        executed += 1
        driver.get(DASHBOARD_URL)
        wait_for_document_ready(driver, 15)
        time.sleep(3.0)

        # Verify card status; retry once if still uncompleted
        refreshed = inspector._parse_dashboard().get("dailySetCards") or []
        match = next((x for x in refreshed if x["title"] == card.title or (card.url and x.get("url") == card.url)), None)
        if match and not match.get("completed"):
            logger.warn(f"【{card.title}】首次核验未打勾，正在重试一次...", "daily")
            _click_card_and_execute(driver, card, DASHBOARD_URL, stop_event=stop_event, is_retry=True)
            driver.get(DASHBOARD_URL)
            wait_for_document_ready(driver, 15)
            time.sleep(3.0)

    final_cards = inspector._parse_dashboard().get("dailySetCards") or []
    verified_done = sum(1 for c in final_cards if c.get("completed"))
    logger.success(f"每日活动处理完毕: {verified_done}/{len(final_cards)} 已打勾。", "daily")
    return {"total": len(final_cards), "executed": executed, "verified_done": verified_done}


def run_earn_daily_tasks(driver, inspector: RewardsInspector, stop_event=None) -> Dict[str, Any]:
    """Execute pending '日常任务' and actionable punch cards on /earn."""
    logger.info("开始检查并执行【积分赚取 · 日常任务 (Earn)】...", "daily")
    bundle = inspector._parse_earn_page(include_search_breakdown=False)
    earn = bundle.get("earn") or {}

    daily_cards = [
        CardTask(
            title=c["title"],
            points=c.get("points", 0),
            category="earn_daily",
            completed=bool(c.get("completed")),
            locked=bool(c.get("locked")),
            url=c.get("url", ""),
        )
        for c in (earn.get("earnDailyCards") or [])
    ]
    punch_cards = [
        CardTask(
            title=c["title"],
            points=c.get("points", 0),
            category="punch_card",
            completed=bool(c.get("completed")),
            locked=bool(c.get("locked")),
            is_punchcard=True,
            url=c.get("url", ""),
            progress_text=c.get("progressText", ""),
        )
        for c in (earn.get("punchCards") or [])
    ]

    pending_daily = [c for c in daily_cards if not c.completed and not c.locked]
    pending_punch = [c for c in punch_cards if not c.completed and not c.locked]

    if not pending_daily and not pending_punch:
        logger.success("日常任务与可执行周期任务均已完成，跳过。", "daily")
        return {"total": len(daily_cards), "executed": 0, "verified_done": len(daily_cards)}

    logger.info(
        f"发现 {len(pending_daily)} 项待完成日常任务，{len(pending_punch)} 项周期任务。",
        "daily",
    )

    executed = 0
    for card in pending_daily:
        if stop_event and stop_event.is_set():
            break
        _click_card_and_execute(driver, card, EARN_URL, stop_event=stop_event)
        executed += 1
        driver.get(EARN_URL)
        wait_for_document_ready(driver, 15)
        time.sleep(3.0)

        # Verify card turned completed; retry once if needed
        refreshed = (inspector._parse_earn_page(include_search_breakdown=False).get("earn") or {}).get("earnDailyCards") or []
        match = next((x for x in refreshed if x["title"] == card.title), None)
        if match and not match.get("completed"):
            logger.warn(f"日常任务【{card.title}】首次未同步完成，重试一次...", "daily")
            _click_card_and_execute(driver, card, EARN_URL, stop_event=stop_event)
            driver.get(EARN_URL)
            wait_for_document_ready(driver, 15)
            time.sleep(3.0)

    for pcard in pending_punch:
        if stop_event and stop_event.is_set():
            break
        _click_card_and_execute(driver, pcard, EARN_URL, stop_event=stop_event)
        executed += 1
        driver.get(EARN_URL)
        wait_for_document_ready(driver, 15)
        time.sleep(2.5)

    final_earn = inspector._parse_earn_page(include_search_breakdown=False).get("earn") or {}
    final_cards = final_earn.get("earnDailyCards") or []
    verified_done = sum(1 for c in final_cards if c.get("completed"))
    logger.success(
        f"日常任务处理完毕: {verified_done}/{len(final_cards)} 已完成 "
        f"({final_earn.get('earnDailyProgressCurrent', 0)}/{final_earn.get('earnDailyProgressMax', 0)} 分)。",
        "daily",
    )
    return {"total": len(final_cards), "executed": executed, "verified_done": verified_done}
