# -*- coding: utf-8 -*-
"""
Executes Daily Set (/dashboard) and Earn Daily Tasks + Punch Cards (/earn),
accepting pre_snap/pre_cards to avoid redundant scrapes, using native Selenium clicks,
and verifying completion via in-browser /api/getuserinfo?type=1 first before DOM fallback.
"""

from __future__ import annotations

import time
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from selenium.common.exceptions import InvalidSessionIdException
from selenium.webdriver.common.by import By

from app.engine.browser import human_sleep, native_click, simulate_scroll, wait_for_document_ready
from app.engine.inspector import DASHBOARD_URL, EARN_URL, RewardsInspector
from app.engine.solvers import solve_page_activities
from app.logger import logger
from app.models import CardTask


def _coerce_cards(raw_cards: Any, default_category: str, is_punchcard: bool = False) -> List[CardTask]:
    out: List[CardTask] = []
    for c in raw_cards or []:
        if isinstance(c, CardTask):
            out.append(c)
        elif isinstance(c, dict):
            kwargs: Dict[str, Any] = {
                "title": c.get("title", ""),
                "points": int(c.get("points", 0) or 0),
                "category": c.get("category") or default_category,
                "completed": bool(c.get("completed")),
                "locked": bool(c.get("locked")),
                "is_punchcard": bool(c.get("is_punchcard", c.get("isPunchCard", is_punchcard))),
                "url": c.get("url", ""),
                "progress_text": c.get("progress_text", c.get("progressText", "")),
            }
            # Pass optional CardTask fields defensively if defined by models.py
            for opt_key in ("offer_id", "hash", "promotion_type"):
                if opt_key in c and hasattr(CardTask, "__dataclass_fields__") and opt_key in CardTask.__dataclass_fields__:
                    kwargs[opt_key] = c.get(opt_key, "")
            out.append(CardTask(**kwargs))
    return out


def _is_fatal_driver_error(exc: Exception) -> bool:
    if isinstance(exc, InvalidSessionIdException):
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "invalid session id",
            "disconnected: not connected to devtools",
            "chrome not reachable",
            "max retries exceeded",
            "connection refused",
            "forcibly closed",
        )
    )


def _call_parse_dashboard(inspector: RewardsInspector, stop_event=None, force_reload: bool = False) -> Dict[str, Any]:
    try:
        return inspector._parse_dashboard(stop_event=stop_event, force_reload=force_reload)
    except TypeError:
        try:
            return inspector._parse_dashboard(stop_event=stop_event)
        except TypeError:
            return inspector._parse_dashboard()


def _call_parse_earn(
    inspector: RewardsInspector,
    include_search_breakdown: bool = False,
    stop_event=None,
    force_reload: bool = False,
) -> Dict[str, Any]:
    try:
        return inspector._parse_earn_page(
            include_search_breakdown=include_search_breakdown,
            stop_event=stop_event,
            force_reload=force_reload,
        )
    except TypeError:
        try:
            return inspector._parse_earn_page(
                include_search_breakdown=include_search_breakdown,
                stop_event=stop_event,
            )
        except TypeError:
            return inspector._parse_earn_page(include_search_breakdown=include_search_breakdown)


def _get_getuserinfo_in_browser(driver, stop_event=None) -> Optional[Dict[str, Any]]:
    if stop_event and stop_event.is_set():
        return None
    try:
        if "rewards.bing.com" not in (driver.current_url or "").lower():
            return None
    except Exception:
        return None
    try:
        from app.engine.rewards_api import fetch_getuserinfo_in_browser  # type: ignore

        data = fetch_getuserinfo_in_browser(driver, stop_event=stop_event)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _promo_matches_card(promo: Dict[str, Any], card: CardTask) -> bool:
    card_offer_id = (getattr(card, "offer_id", "") or "").strip().lower()
    promo_name = str(promo.get("name") or promo.get("offerId") or "").strip().lower()
    if card_offer_id and promo_name and card_offer_id == promo_name:
        return True

    card_title = (card.title or "").strip().lower()
    promo_title = str(promo.get("title") or "").strip().lower()
    if card_title and card_title != "每日活动" and promo_title and (card_title == promo_title or card_title in promo_title or promo_title in card_title):
        return True

    card_url = (card.url or "").strip().lower()
    promo_url = str(promo.get("destinationUrl") or "").strip().lower()
    if card_url and promo_url and (card_url == promo_url or card_url.endswith(promo_url) or promo_url.endswith(card_url)):
        return True

    return False


def _extract_api_promos(data: Optional[Dict[str, Any]], category: str) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(data, dict):
        return None
    dashboard = data.get("dashboard") if isinstance(data.get("dashboard"), dict) else data
    if not isinstance(dashboard, dict):
        return None

    if category == "daily_set":
        ds_map = dashboard.get("dailySetPromotions")
        if not isinstance(ds_map, dict) or not ds_map:
            return None
        try:
            from app.engine.rewards_api import _pick_today_daily_set  # type: ignore

            picked = _pick_today_daily_set(ds_map)
            if isinstance(picked, list) and picked:
                return [p for p in picked if isinstance(p, dict)]
        except Exception:
            pass
        today_key = date.today().strftime("%m/%d/%Y")
        promos = ds_map.get(today_key)
        if isinstance(promos, list) and promos:
            return [p for p in promos if isinstance(p, dict)]
        today_alt = f"{date.today().month}/{date.today().day}/{date.today().year}"
        promos = ds_map.get(today_alt)
        if isinstance(promos, list) and promos:
            return [p for p in promos if isinstance(p, dict)]
        return None

    if category == "earn_daily":
        more = dashboard.get("morePromotions")
        if isinstance(more, list):
            return [p for p in more if isinstance(p, dict)]
    return None


def _verify_card_completed_via_api(driver, card: CardTask, category: str, stop_event=None) -> Optional[bool]:
    """
    Query /api/getuserinfo?type=1 inside the active rewards.bing.com tab to verify whether
    `card` has transitioned to complete=True. Returns True/False if matched, else None.
    """
    raw = _get_getuserinfo_in_browser(driver, stop_event=stop_event)
    promos = _extract_api_promos(raw, category)
    if not promos:
        return None
    for promo in promos:
        if _promo_matches_card(promo, card):
            if "complete" in promo:
                return bool(promo.get("complete"))
            p_cur = int(promo.get("pointProgress") or 0)
            p_max = int(promo.get("pointProgressMax") or 0)
            if p_max > 0:
                return p_cur >= p_max
    return None


def _click_card_and_execute(driver, card: CardTask, return_url: str, stop_event=None, is_retry: bool = False) -> bool:
    if stop_event and stop_event.is_set():
        return False

    logger.info(f"正在执行任务: 【{card.title}】 (+{card.points} 分)", "daily")
    initial_window = None
    initial_windows: set = set()
    new_windows: set = set()
    try:
        initial_window = driver.current_window_handle
        initial_windows = set(driver.window_handles)

        # Scroll target card into view and click natively (ActionChains / element.click; JS click last resort)
        clicked = False
        try:
            target_el = None
            card_url_tail = card.url.replace("https://rewards.bing.com", "") if card.url else ""
            for selector in ("a[href]", "button, [role='link'], [role='button']"):
                links = driver.find_elements(By.CSS_SELECTOR, selector)
                for el in links:
                    if stop_event and stop_event.is_set():
                        return False
                    try:
                        if not el.is_displayed():
                            continue
                        if selector != "a[href]" and el.get_attribute("aria-expanded") is not None:
                            continue
                        txt = (el.text or "").strip()
                        href = (el.get_attribute("href") or "").strip()
                        if (card.title and card.title != "每日活动" and card.title in txt) or (
                            card.url and href and (href == card.url or (card_url_tail and href.endswith(card_url_tail)))
                        ):
                            target_el = el
                            break
                    except Exception:
                        continue
                if target_el is not None:
                    break
            if target_el is not None:
                clicked = native_click(driver, target_el, pause_range=(0.35, 0.75), js_fallback=True, stop_event=stop_event)
        except Exception:
            if stop_event and stop_event.is_set():
                return False

        if stop_event and stop_event.is_set():
            return False

        if not clicked and card.url:
            target_url = card.url
            logger.info(f"未命中卡片原生点击，兜底通过 window.open 打开任务链接: {target_url[:80]}", "daily")
            driver.execute_script("window.open(arguments[0], '_blank');", target_url)

        if human_sleep(3.2 if is_retry else 2.5, 4.2 if is_retry else 3.5, stop_event):
            return False

        new_windows = set(driver.window_handles) - initial_windows
        switched_or_navigated = False

        if new_windows:
            tab = list(new_windows)[0]
            driver.switch_to.window(tab)
            switched_or_navigated = True
        elif return_url not in (driver.current_url or ""):
            switched_or_navigated = True
        elif card.url:
            logger.info(f"卡片点击未弹出新标签页，兜底通过 window.open 打开任务链接: {card.url[:80]}", "daily")
            driver.execute_script("window.open(arguments[0], '_blank');", card.url)
            if human_sleep(2.2, 3.0, stop_event):
                return False
            new_windows = set(driver.window_handles) - initial_windows
            if new_windows:
                driver.switch_to.window(list(new_windows)[0])
                switched_or_navigated = True

        if stop_event and stop_event.is_set():
            return False

        if switched_or_navigated:
            try:
                wait_for_document_ready(driver, timeout=12, stop_event=stop_event)
            except Exception:
                if stop_event and stop_event.is_set():
                    return False

        if stop_event and stop_event.is_set():
            return False

        cur_url = (driver.current_url or "").lower()
        if card.is_punchcard or "/earn/quest/" in cur_url or "/punchcard/" in cur_url:
            _handle_punchcard(driver, stop_event=stop_event)
        else:
            solve_page_activities(driver, stop_event=stop_event)
            if stop_event and stop_event.is_set():
                return False
            wait_low, wait_high = (10.0, 13.0) if is_retry else (7.0, 9.5)
            logger.info(f"保持前台视口约 {int(round(wait_low))} 秒等待积分信标确认...", "daily")
            if human_sleep(wait_low, wait_high, stop_event):
                return False

        if stop_event and stop_event.is_set():
            return False

        if not new_windows:
            driver.get(return_url)
            wait_for_document_ready(driver, 15, stop_event=stop_event)

        if human_sleep(1.6, 2.6, stop_event):
            return False
        return True
    except Exception:
        if stop_event and stop_event.is_set():
            logger.info("任务卡片执行已响应停止信号，安全中止。", "daily")
            return False
        raise
    finally:
        # Always close any extra tabs opened during execution and restore initial_window
        # (skip WebDriver calls if stop_event is already set so shutdown stays instantaneous)
        if initial_windows and not (stop_event and stop_event.is_set()):
            try:
                for h in list(driver.window_handles):
                    if h not in initial_windows:
                        try:
                            driver.switch_to.window(h)
                            driver.close()
                        except Exception:
                            pass
                if initial_window:
                    try:
                        driver.switch_to.window(initial_window)
                    except Exception:
                        if driver.window_handles:
                            driver.switch_to.window(driver.window_handles[0])
            except Exception:
                pass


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
    if stop_event and stop_event.is_set():
        return
    try:
        before = set(driver.window_handles)
        before_url = driver.current_url or ""

        # Locate CTA element and perform native Selenium click (JS click only as explicit last resort)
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
                    if (cta) return cta;
                }
                return null;
                """,
                title,
            )
            if cta_el is not None:
                native_click(driver, cta_el, pause_range=(0.3, 0.65), js_fallback=True, stop_event=stop_event)
        except Exception:
            if stop_event and stop_event.is_set():
                return

        if human_sleep(2.5, 3.6, stop_event):
            return
        new_ws = set(driver.window_handles) - before

        if not new_ws and (driver.current_url or "") == before_url and cta_href and cta_href.startswith("http"):
            logger.info(f"按钮未弹出新标签页，兜底打开链接: {cta_href[:80]}", "daily")
            driver.execute_script("window.open(arguments[0], '_blank');", cta_href)
            if human_sleep(2.5, 3.5, stop_event):
                return
            new_ws = set(driver.window_handles) - before

        if new_ws:
            try:
                driver.switch_to.window(list(new_ws)[0])
                try:
                    wait_for_document_ready(driver, timeout=12, stop_event=stop_event)
                except Exception:
                    if stop_event and stop_event.is_set():
                        return
                solve_page_activities(driver, stop_event=stop_event)
                if stop_event and stop_event.is_set():
                    return
                simulate_scroll(driver, steps=3, stop_event=stop_event)
                if human_sleep(8.5, 11.5, stop_event):
                    return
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
                        driver.switch_to.window(punch_window)
                    except Exception:
                        pass
        elif (driver.current_url or "") != before_url:
            solve_page_activities(driver, stop_event=stop_event)
            if stop_event and stop_event.is_set():
                return
            simulate_scroll(driver, steps=3, stop_event=stop_event)
            if human_sleep(8.5, 11.5, stop_event):
                return
            driver.get(before_url)
            wait_for_document_ready(driver, 15, stop_event=stop_event)

        human_sleep(1.3, 2.2, stop_event)
    except Exception:
        if stop_event and stop_event.is_set():
            return
        raise


def _handle_punchcard(driver, stop_event=None) -> int:
    if stop_event and stop_event.is_set():
        return 0
    logger.info("正在解析周期打卡任务详情页...", "daily")
    if human_sleep(2.5, 3.5, stop_event):
        return 0
    try:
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
            if stop_event and stop_event.is_set():
                break

            # Refresh quest page and verify completion; retry once if still uncompleted
            driver.get(quest_url)
            wait_for_document_ready(driver, 15, stop_event=stop_event)
            if human_sleep(2.4, 3.4, stop_event):
                break
            latest = _scan_punchcard_subtasks(driver)
            matched = next((x for x in latest if x["title"] == title), None)
            if matched and matched.get("isDone"):
                logger.success(f"周期子任务【{title}】核验已完成！", "daily")
                done_count += 1
            elif matched and not matched.get("ctaDisabled"):
                logger.warn(f"周期子任务【{title}】刷新后仍未标记完成，正在重试一次真实点击...", "daily")
                _execute_punchcard_subtask(driver, title, matched.get("ctaHref", ""), punch_window, stop_event=stop_event)
                if stop_event and stop_event.is_set():
                    break
                driver.get(quest_url)
                wait_for_document_ready(driver, 15, stop_event=stop_event)
                if human_sleep(2.4, 3.4, stop_event):
                    break
                latest2 = _scan_punchcard_subtasks(driver)
                matched2 = next((x for x in latest2 if x["title"] == title), None)
                if matched2 and matched2.get("isDone"):
                    logger.success(f"周期子任务【{title}】重试后核验已完成！", "daily")
                    done_count += 1
                else:
                    logger.warn(f"周期子任务【{title}】仍未打勾（可能需要额外交互或等待同步）。", "daily")

        return done_count
    except Exception:
        if stop_event and stop_event.is_set():
            return 0
        raise


def run_daily_set(
    driver,
    inspector: RewardsInspector,
    stop_event=None,
    pre_snap=None,
    pre_cards: Optional[List[CardTask]] = None,
) -> Dict[str, Any]:
    """Execute pending Daily Set (每日活动) cards on /dashboard."""
    if stop_event and stop_event.is_set():
        logger.info("每日活动已响应停止信号，跳过执行。", "daily")
        return {"total": 0, "executed": 0, "verified_done": 0}

    logger.info("开始检查并执行【每日活动 (Daily Set)】...", "daily")

    cards: List[CardTask] = []
    executed = 0
    try:
        used_pre_data = False
        if pre_cards is not None:
            cards = _coerce_cards(pre_cards, "daily_set")
            used_pre_data = True
        elif pre_snap is not None and getattr(pre_snap, "daily_set_cards", None):
            snap_cards = _coerce_cards(pre_snap.daily_set_cards, "daily_set")
            snap_target = int(getattr(pre_snap, "daily_set_target", 0) or 0)
            snap_current = int(getattr(pre_snap, "daily_set_current", 0) or 0)
            # Only reuse pre_snap when it captured all target cards (or all daily set tasks are already done)
            if snap_target <= 0 or len(snap_cards) >= snap_target or snap_current >= snap_target:
                cards = snap_cards
                used_pre_data = True

        if not used_pre_data:
            dash = _call_parse_dashboard(inspector, stop_event=stop_event, force_reload=False)
            cards = _coerce_cards(dash.get("dailySetCards") or [], "daily_set")

        if stop_event and stop_event.is_set():
            return {"total": len(cards), "executed": 0, "verified_done": sum(1 for c in cards if c.completed)}

        pending = [c for c in cards if not c.completed and not c.locked]
        if not pending:
            logger.success(f"每日活动已全部完成 ({len(cards)}/{len(cards)})，跳过。", "daily")
            return {"total": len(cards), "executed": 0, "verified_done": len(cards)}

        # Navigate to /dashboard once if we reused pre_snap and aren't currently on /dashboard
        try:
            if "rewards.bing.com/dashboard" not in (driver.current_url or "").lower():
                driver.get(DASHBOARD_URL)
                wait_for_document_ready(driver, 15, stop_event=stop_event)
                if human_sleep(2.0, 3.2, stop_event):
                    return {"total": len(cards), "executed": 0, "verified_done": sum(1 for c in cards if c.completed)}
        except Exception:
            if stop_event and stop_event.is_set():
                return {"total": len(cards), "executed": 0, "verified_done": sum(1 for c in cards if c.completed)}

        logger.info(f"发现 {len(pending)} 项待完成每日活动。", "daily")
        for card in pending:
            if stop_event and stop_event.is_set():
                break
            try:
                if not _click_card_and_execute(driver, card, DASHBOARD_URL, stop_event=stop_event):
                    if stop_event and stop_event.is_set():
                        break
                executed += 1
                if stop_event and stop_event.is_set():
                    break

                # Verify card status via in-browser getuserinfo API first; fall back to DOM reload
                api_done = _verify_card_completed_via_api(driver, card, "daily_set", stop_event=stop_event)
                if api_done is True:
                    logger.success(f"【{card.title}】API 核验已完成。", "daily")
                    continue

                needs_retry = False
                if api_done is False:
                    needs_retry = True
                else:
                    driver.get(DASHBOARD_URL)
                    wait_for_document_ready(driver, 15, stop_event=stop_event)
                    if human_sleep(2.4, 3.4, stop_event):
                        break
                    refreshed = _call_parse_dashboard(inspector, stop_event=stop_event, force_reload=False).get("dailySetCards") or []
                    match = next(
                        (x for x in refreshed if x["title"] == card.title or (card.url and x.get("url") == card.url)),
                        None,
                    )
                    if match and not match.get("completed"):
                        needs_retry = True

                if needs_retry and not (stop_event and stop_event.is_set()):
                    logger.warn(f"【{card.title}】首次核验未打勾，正在重试一次...", "daily")
                    _click_card_and_execute(driver, card, DASHBOARD_URL, stop_event=stop_event, is_retry=True)
                    if stop_event and stop_event.is_set():
                        break
                    api_retry_done = _verify_card_completed_via_api(driver, card, "daily_set", stop_event=stop_event)
                    if api_retry_done is None and not (stop_event and stop_event.is_set()):
                        driver.get(DASHBOARD_URL)
                        wait_for_document_ready(driver, 15, stop_event=stop_event)
                        if human_sleep(2.2, 3.2, stop_event):
                            break
            except Exception as card_err:
                if stop_event and stop_event.is_set():
                    break
                if _is_fatal_driver_error(card_err):
                    raise
                logger.warn(f"每日活动【{card.title}】执行异常，跳过并继续下一项: {card_err}", "daily")
                try:
                    driver.get(DASHBOARD_URL)
                    wait_for_document_ready(driver, 15, stop_event=stop_event)
                except Exception:
                    pass

        if stop_event and stop_event.is_set():
            logger.info("每日活动已响应停止信号，安全退出。", "daily")
            return {"total": len(cards), "executed": executed, "verified_done": sum(1 for c in cards if c.completed)}

        # Final summary via API first, falling back to freshly reloaded DOM
        api_promos = _extract_api_promos(_get_getuserinfo_in_browser(driver, stop_event=stop_event), "daily_set")
        if api_promos:
            total = len(api_promos)
            verified_done = sum(1 for p in api_promos if p.get("complete"))
        else:
            final_cards = _call_parse_dashboard(inspector, stop_event=stop_event, force_reload=True).get("dailySetCards") or []
            total = len(final_cards)
            verified_done = sum(1 for c in final_cards if c.get("completed"))

        logger.success(f"每日活动处理完毕: {verified_done}/{total} 已打勾。", "daily")
        return {"total": total, "executed": executed, "verified_done": verified_done}
    except Exception:
        if stop_event and stop_event.is_set():
            logger.info("每日活动已响应停止信号并退出。", "daily")
            return {"total": len(cards), "executed": executed, "verified_done": sum(1 for c in cards if c.completed)}
        raise


def run_earn_daily_tasks(
    driver,
    inspector: RewardsInspector,
    stop_event=None,
    pre_snap=None,
    pre_cards: Optional[List[CardTask]] = None,
    pre_punch_cards: Optional[List[CardTask]] = None,
) -> Dict[str, Any]:
    """Execute pending '日常任务' and actionable punch cards on /earn."""
    if stop_event and stop_event.is_set():
        logger.info("日常任务已响应停止信号，跳过执行。", "daily")
        return {"total": 0, "executed": 0, "verified_done": 0}

    logger.info("开始检查并执行【积分赚取 · 日常任务 (Earn)】...", "daily")

    daily_cards: List[CardTask] = []
    punch_cards: List[CardTask] = []
    executed = 0
    try:
        used_pre_data = False

        if pre_cards is not None or pre_punch_cards is not None:
            daily_cards = _coerce_cards(pre_cards or [], "earn_daily")
            punch_cards = _coerce_cards(pre_punch_cards or [], "punch_card", is_punchcard=True)
            used_pre_data = True
        elif pre_snap is not None and (
            getattr(pre_snap, "earn_daily_cards", None) is not None
            or getattr(pre_snap, "punch_cards", None) is not None
        ):
            snap_daily = getattr(pre_snap, "earn_daily_cards", None) or []
            snap_punch = getattr(pre_snap, "punch_cards", None) or []
            # Only skip initial /earn scrape if pre_snap actually populated cards (or explicitly reported 0/0)
            snap_ed_max = int(getattr(pre_snap, "earn_daily_points_max", 0) or 0)
            snap_ed_cur = int(getattr(pre_snap, "earn_daily_points_current", 0) or 0)
            if snap_daily or snap_punch or (snap_ed_max > 0 and snap_ed_cur >= snap_ed_max):
                daily_cards = _coerce_cards(snap_daily, "earn_daily")
                punch_cards = _coerce_cards(snap_punch, "punch_card", is_punchcard=True)
                used_pre_data = True

        if not used_pre_data:
            bundle = _call_parse_earn(inspector, include_search_breakdown=False, stop_event=stop_event, force_reload=False)
            earn = bundle.get("earn") or {}
            daily_cards = _coerce_cards(earn.get("earnDailyCards") or [], "earn_daily")
            punch_cards = _coerce_cards(earn.get("punchCards") or [], "punch_card", is_punchcard=True)

        if stop_event and stop_event.is_set():
            return {"total": len(daily_cards), "executed": 0, "verified_done": sum(1 for c in daily_cards if c.completed)}

        pending_daily = [c for c in daily_cards if not c.completed and not c.locked]
        pending_punch = [c for c in punch_cards if not c.completed and not c.locked]

        if not pending_daily and not pending_punch:
            logger.success("日常任务与可执行周期任务均已完成，跳过。", "daily")
            return {"total": len(daily_cards), "executed": 0, "verified_done": len(daily_cards)}

        # Navigate to /earn once if we reused pre_snap and aren't currently on /earn
        try:
            if "rewards.bing.com/earn" not in (driver.current_url or "").lower():
                driver.get(EARN_URL)
                wait_for_document_ready(driver, 15, stop_event=stop_event)
                if human_sleep(2.2, 3.4, stop_event):
                    return {"total": len(daily_cards), "executed": 0, "verified_done": sum(1 for c in daily_cards if c.completed)}
        except Exception:
            if stop_event and stop_event.is_set():
                return {"total": len(daily_cards), "executed": 0, "verified_done": sum(1 for c in daily_cards if c.completed)}

        logger.info(
            f"发现 {len(pending_daily)} 项待完成日常任务，{len(pending_punch)} 项周期任务。",
            "daily",
        )

        for card in pending_daily:
            if stop_event and stop_event.is_set():
                break
            try:
                if not _click_card_and_execute(driver, card, EARN_URL, stop_event=stop_event):
                    if stop_event and stop_event.is_set():
                        break
                executed += 1
                if stop_event and stop_event.is_set():
                    break

                # Verify card turned completed via in-browser getuserinfo API first; fall back to DOM
                api_done = _verify_card_completed_via_api(driver, card, "earn_daily", stop_event=stop_event)
                if api_done is True:
                    logger.success(f"日常任务【{card.title}】API 核验已完成。", "daily")
                    continue

                needs_retry = False
                if api_done is False:
                    needs_retry = True
                else:
                    driver.get(EARN_URL)
                    wait_for_document_ready(driver, 15, stop_event=stop_event)
                    if human_sleep(2.4, 3.4, stop_event):
                        break
                    refreshed = (_call_parse_earn(inspector, include_search_breakdown=False, stop_event=stop_event, force_reload=False).get("earn") or {}).get("earnDailyCards") or []
                    match = next(
                        (x for x in refreshed if x["title"] == card.title or (card.url and x.get("url") == card.url)),
                        None,
                    )
                    if match and not match.get("completed"):
                        needs_retry = True

                if needs_retry and not (stop_event and stop_event.is_set()):
                    logger.warn(f"日常任务【{card.title}】首次未同步完成，重试一次...", "daily")
                    _click_card_and_execute(driver, card, EARN_URL, stop_event=stop_event, is_retry=True)
                    if stop_event and stop_event.is_set():
                        break
                    api_retry_done = _verify_card_completed_via_api(driver, card, "earn_daily", stop_event=stop_event)
                    if api_retry_done is None and not (stop_event and stop_event.is_set()):
                        driver.get(EARN_URL)
                        wait_for_document_ready(driver, 15, stop_event=stop_event)
                        if human_sleep(2.2, 3.2, stop_event):
                            break
            except Exception as card_err:
                if stop_event and stop_event.is_set():
                    break
                if _is_fatal_driver_error(card_err):
                    raise
                logger.warn(f"日常任务【{card.title}】执行异常，跳过并继续下一项: {card_err}", "daily")
                try:
                    driver.get(EARN_URL)
                    wait_for_document_ready(driver, 15, stop_event=stop_event)
                except Exception:
                    pass

        for pcard in pending_punch:
            if stop_event and stop_event.is_set():
                break
            try:
                if not _click_card_and_execute(driver, pcard, EARN_URL, stop_event=stop_event):
                    if stop_event and stop_event.is_set():
                        break
                executed += 1
                if stop_event and stop_event.is_set():
                    break
                driver.get(EARN_URL)
                wait_for_document_ready(driver, 15, stop_event=stop_event)
                if human_sleep(2.0, 3.0, stop_event):
                    break
            except Exception as card_err:
                if stop_event and stop_event.is_set():
                    break
                if _is_fatal_driver_error(card_err):
                    raise
                logger.warn(f"周期任务【{pcard.title}】执行异常，跳过并继续下一项: {card_err}", "daily")
                try:
                    driver.get(EARN_URL)
                    wait_for_document_ready(driver, 15, stop_event=stop_event)
                except Exception:
                    pass

        if stop_event and stop_event.is_set():
            logger.info("日常任务已响应停止信号，安全退出。", "daily")
            return {"total": len(daily_cards), "executed": executed, "verified_done": sum(1 for c in daily_cards if c.completed)}

        # Compute final completion summary via API if possible, else freshly reloaded DOM fallback
        api_more = _extract_api_promos(_get_getuserinfo_in_browser(driver, stop_event=stop_event), "earn_daily")
        if api_more and daily_cards:
            matched_done = 0
            matched_total = 0
            for c in daily_cards:
                p = next((x for x in api_more if _promo_matches_card(x, c)), None)
                if p is not None:
                    matched_total += 1
                    if p.get("complete"):
                        matched_done += 1
            if matched_total == len(daily_cards):
                logger.success(
                    f"日常任务处理完毕: {matched_done}/{matched_total} 已完成 (API 核验)。",
                    "daily",
                )
                return {"total": matched_total, "executed": executed, "verified_done": matched_done}

        final_earn = _call_parse_earn(inspector, include_search_breakdown=False, stop_event=stop_event, force_reload=True).get("earn") or {}
        final_cards = final_earn.get("earnDailyCards") or []
        verified_done = sum(1 for c in final_cards if c.get("completed"))
        logger.success(
            f"日常任务处理完毕: {verified_done}/{len(final_cards)} 已完成 "
            f"({final_earn.get('earnDailyProgressCurrent', 0)}/{final_earn.get('earnDailyProgressMax', 0)} 分)。",
            "daily",
        )
        return {"total": len(final_cards), "executed": executed, "verified_done": verified_done}
    except Exception:
        if stop_event and stop_event.is_set():
            logger.info("日常任务已响应停止信号并退出。", "daily")
            return {"total": len(daily_cards), "executed": executed, "verified_done": sum(1 for c in daily_cards if c.completed)}
        raise
