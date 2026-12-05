# -*- coding: utf-8 -*-
"""
Human-like Bing PC Search engine with:
- Real Bing search box interaction (#sb_form_q typing with randomized per-char delays + Enter / occasional autosuggest)
- Dynamic daily cap detection (pre_search_status + in-browser getuserinfo API fast path + DOM fallback)
- Anti-cooldown pacing (3-4 query mini-batches, 20-45s default delays, ~30% organic SERP click & 5-12s dwell)
- Immediate first-zero-gain cooldown guard (never hammers into a 15-min cooldown wall)
- 30-day deduplicated natural & trending keyword selection
"""

from __future__ import annotations

import math
import random
import time
import urllib.parse
from typing import Any, Dict, List, Optional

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
from app.engine.inspector import DASHBOARD_URL, RewardsInspector
from app.logger import logger
from app.models import SearchStatus
from data.keywords import get_search_keywords

BING_HOME_URL = "https://www.bing.com/"
VALID_SEARCH_SOURCES = {"points_breakdown", "api", "getuserinfo", "api_getuserinfo", "in_browser_api"}


def _parse_pc_search_from_getuserinfo(data: Optional[Dict[str, Any]]) -> Optional[SearchStatus]:
    """Parse PC search counters from /api/getuserinfo?type=1 response JSON."""
    if not isinstance(data, dict):
        return None
    dashboard = data.get("dashboard") if isinstance(data.get("dashboard"), dict) else data
    user_status = dashboard.get("userStatus") if isinstance(dashboard, dict) else None
    if not isinstance(user_status, dict):
        return None
    counters = user_status.get("counters")
    if not isinstance(counters, dict):
        return None
    pc_list = counters.get("pcSearch")
    if not isinstance(pc_list, list) or not pc_list:
        return None

    cur = 0
    max_pts = 0
    for item in pc_list:
        if not isinstance(item, dict):
            continue
        cur += int(item.get("pointProgress") or 0)
        max_pts += int(item.get("pointProgressMax") or 0)

    if max_pts <= 0:
        return None
    pts_per = 5 if (max_pts >= 100 and max_pts % 5 == 0 and max_pts % 3 != 0) else 3
    return SearchStatus(
        current=cur,
        max_points=max_pts,
        pts_per_search=pts_per,
        source="api_getuserinfo",
    )


def _is_valid_search_status(status: Optional[SearchStatus]) -> bool:
    if status is None:
        return False
    max_pts = int(getattr(status, "max_points", 0) or 0)
    src = (getattr(status, "source", "") or "").strip().lower()
    if max_pts <= 0:
        return False
    if src in ("unknown", "fallback", ""):
        return False
    return True


def _is_on_bing_search_site(url: str) -> bool:
    low = (url or "").lower()
    return ("bing.com" in low) and ("rewards.bing.com" not in low) and ("login." not in low)


class BingSearcher:
    def __init__(self, driver, inspector: RewardsInspector):
        self.driver = driver
        self.inspector = inspector

    def _find_search_box(self, timeout: float = 6.0, stop_event=None):
        end = time.time() + timeout
        while time.time() < end:
            if stop_event and stop_event.is_set():
                return None
            for selector in ("#sb_form_q", "textarea[name='q']", "input[name='q']"):
                if stop_event and stop_event.is_set():
                    return None
                try:
                    els = self.driver.find_elements(By.CSS_SELECTOR, selector)
                    for el in els:
                        if el.is_displayed() and el.is_enabled():
                            return el
                except Exception:
                    if stop_event and stop_event.is_set():
                        return None
                    continue
            if interruptible_sleep(0.25, stop_event):
                return None
        return None

    def _ensure_on_bing(self, stop_event=None) -> bool:
        if stop_event and stop_event.is_set():
            return False
        try:
            cur_url = self.driver.current_url or ""
        except Exception:
            if stop_event and stop_event.is_set():
                return False
            cur_url = ""
        if not _is_on_bing_search_site(cur_url):
            self.driver.get(BING_HOME_URL)
            if not wait_for_document_ready(self.driver, 15, stop_event=stop_event):
                if stop_event and stop_event.is_set():
                    return False
            if human_sleep(1.2, 2.4, stop_event):
                return False
        return self._find_search_box(timeout=6.0, stop_event=stop_event) is not None

    def _type_and_submit_query(self, query: str, stop_event=None) -> bool:
        """
        Interact with the real Bing search box (#sb_form_q): click, clear, type with
        human-like 35-110ms per-character delays, and submit via Enter or occasional autosuggest click.
        Falls back safely to direct Bing search navigation if #sb_form_q is unavailable.
        """
        if stop_event and stop_event.is_set():
            return False

        box = self._find_search_box(timeout=4.0, stop_event=stop_event)
        if stop_event and stop_event.is_set():
            return False
        if box is None:
            self.driver.get(BING_HOME_URL)
            wait_for_document_ready(self.driver, 15, stop_event=stop_event)
            if human_sleep(1.0, 2.0, stop_event):
                return False
            box = self._find_search_box(timeout=6.0, stop_event=stop_event)
            if stop_event and stop_event.is_set():
                return False

        if box is None:
            logger.warn("未找到必应搜索框 (#sb_form_q)，使用安全直达兜底。", "search")
            fallback_url = f"https://www.bing.com/search?q={urllib.parse.quote(query)}"
            self.driver.get(fallback_url)
            wait_for_document_ready(self.driver, 12, stop_event=stop_event)
            return not (stop_event and stop_event.is_set())

        try:
            prev_url = self.driver.current_url or ""
        except Exception:
            if stop_event and stop_event.is_set():
                return False
            prev_url = ""

        # Click search box natively
        native_click(self.driver, box, pause_range=(0.12, 0.35), js_fallback=True, stop_event=stop_event)
        if stop_event and stop_event.is_set():
            return False

        # Clear existing text naturally
        try:
            box.send_keys(Keys.CONTROL, "a")
            if interruptible_sleep(random.uniform(0.04, 0.10), stop_event):
                return False
            box.send_keys(Keys.BACKSPACE)
            if interruptible_sleep(random.uniform(0.06, 0.14), stop_event):
                return False
            remaining_val = box.get_attribute("value") or ""
            if remaining_val:
                box.clear()
        except Exception:
            if stop_event and stop_event.is_set():
                return False
            try:
                box.clear()
            except Exception:
                if stop_event and stop_event.is_set():
                    return False

        # Type character-by-character with natural 35-110ms jitter
        try:
            for ch in query:
                if stop_event and stop_event.is_set():
                    return False
                box.send_keys(ch)
                if interruptible_sleep(random.uniform(0.035, 0.110), stop_event):
                    return False
        except Exception:
            if stop_event and stop_event.is_set():
                return False
            # Re-locate once if element went stale mid-type
            box = self._find_search_box(timeout=3.0, stop_event=stop_event)
            if stop_event and stop_event.is_set():
                return False
            if box is None:
                self.driver.get(f"https://www.bing.com/search?q={urllib.parse.quote(query)}")
                wait_for_document_ready(self.driver, 12, stop_event=stop_event)
                return not (stop_event and stop_event.is_set())
            box.clear()
            box.send_keys(query)

        if human_sleep(0.25, 0.75, stop_event):
            return False

        # Occasionally (~18%) click an autosuggest item instead of pressing Enter
        submitted = False
        if random.random() < 0.18:
            try:
                suggestions = self.driver.find_elements(
                    By.CSS_SELECTOR,
                    "#sa_ul li.sa_sg, ul#sa_ul li[role='option'], .sa_as li.sa_sg",
                )
                visible_sugg = [s for s in suggestions[:3] if s.is_displayed()]
                if visible_sugg:
                    chosen = random.choice(visible_sugg)
                    if native_click(self.driver, chosen, pause_range=(0.1, 0.25), js_fallback=False, stop_event=stop_event):
                        if human_sleep(1.0, 1.8, stop_event):
                            return False
                        if (self.driver.current_url or "") != prev_url and "/search" in (self.driver.current_url or "").lower():
                            submitted = True
            except Exception:
                if stop_event and stop_event.is_set():
                    return False

        if stop_event and stop_event.is_set():
            return False

        if not submitted:
            try:
                box.send_keys(Keys.RETURN)
            except Exception:
                if stop_event and stop_event.is_set():
                    return False
                try:
                    ActionChains(self.driver).send_keys(Keys.RETURN).perform()
                except Exception:
                    if stop_event and stop_event.is_set():
                        return False
                    self.driver.get(f"https://www.bing.com/search?q={urllib.parse.quote(query)}")

            # Wait briefly for navigation to begin so wait_for_document_ready does not return 0ms
            # against the previous SERP's already-complete document.readyState!
            nav_started = False
            nav_deadline = time.monotonic() + 2.0
            while time.monotonic() < nav_deadline:
                if stop_event and stop_event.is_set():
                    return False
                try:
                    cur_u = self.driver.current_url or ""
                    if prev_url and cur_u != prev_url:
                        nav_started = True
                        break
                    rs = self.driver.execute_script("return document.readyState;")
                    if rs and rs != "complete":
                        nav_started = True
                        break
                except Exception:
                    nav_started = True
                    break
                if interruptible_sleep(0.15, stop_event):
                    return False

            # If Enter didn't trigger navigation (e.g. lost focus), try clicking Bing's native search button
            if not nav_started and not (stop_event and stop_event.is_set()):
                try:
                    submit_btns = self.driver.find_elements(
                        By.CSS_SELECTOR,
                        "#sb_form_go, label[for='sb_form_go'], #search_icon",
                    )
                    for sb in submit_btns:
                        try:
                            if sb.is_displayed():
                                if native_click(self.driver, sb, pause_range=(0.1, 0.25), js_fallback=True, stop_event=stop_event):
                                    retry_deadline = time.monotonic() + 2.0
                                    while time.monotonic() < retry_deadline:
                                        if stop_event and stop_event.is_set():
                                            return False
                                        try:
                                            if (self.driver.current_url or "") != prev_url:
                                                break
                                        except Exception:
                                            break
                                        if interruptible_sleep(0.15, stop_event):
                                            return False
                                break
                        except Exception:
                            continue
                except Exception:
                    pass

        wait_for_document_ready(self.driver, 12, stop_event=stop_event)
        return not (stop_event and stop_event.is_set())

    def _maybe_click_organic_result(self, stop_event=None) -> bool:
        """
        With ~30% probability, natively click an organic Bing SERP result,
        dwell 5-12 seconds with natural scrolling, and return to the SERP.
        """
        if random.random() >= 0.30:
            return False
        if stop_event and stop_event.is_set():
            return False

        try:
            links = self.driver.find_elements(By.CSS_SELECTOR, "#b_results li.b_algo h2 a[href^='http']")
            visible: List[Any] = []
            for a in links[:6]:
                if stop_event and stop_event.is_set():
                    return False
                try:
                    href = (a.get_attribute("href") or "").lower()
                    if a.is_displayed() and href.startswith("http") and "bing.com/ck/" not in href[:20]:
                        visible.append(a)
                except Exception:
                    continue
            if not visible:
                return False

            target = random.choice(visible[:4])
            search_tab = self.driver.current_window_handle
            before_handles = set(self.driver.window_handles)
            before_url = self.driver.current_url or ""

            if not native_click(self.driver, target, pause_range=(0.2, 0.5), js_fallback=False, stop_event=stop_event):
                return False

            if human_sleep(1.2, 2.2, stop_event):
                return False
            new_handles = set(self.driver.window_handles) - before_handles

            if new_handles:
                result_tab = list(new_handles)[0]
                try:
                    self.driver.switch_to.window(result_tab)
                    wait_for_document_ready(self.driver, 10, stop_event=stop_event)
                    if not (stop_event and stop_event.is_set()):
                        simulate_scroll(self.driver, steps=random.randint(1, 3), stop_event=stop_event)
                    if not (stop_event and stop_event.is_set()):
                        human_sleep(5.0, 12.0, stop_event)
                finally:
                    if not (stop_event and stop_event.is_set()):
                        try:
                            for h in list(self.driver.window_handles):
                                if h not in before_handles:
                                    try:
                                        self.driver.switch_to.window(h)
                                        self.driver.close()
                                    except Exception:
                                        pass
                            try:
                                self.driver.switch_to.window(search_tab)
                            except Exception:
                                if self.driver.window_handles:
                                    self.driver.switch_to.window(self.driver.window_handles[0])
                        except Exception:
                            pass
                return True

            # Opened in the same tab
            if (self.driver.current_url or "") != before_url:
                try:
                    wait_for_document_ready(self.driver, 10, stop_event=stop_event)
                    if not (stop_event and stop_event.is_set()):
                        simulate_scroll(self.driver, steps=random.randint(1, 3), stop_event=stop_event)
                    if not (stop_event and stop_event.is_set()):
                        human_sleep(5.0, 12.0, stop_event)
                finally:
                    if not (stop_event and stop_event.is_set()):
                        try:
                            self.driver.back()
                            wait_for_document_ready(self.driver, 10, stop_event=stop_event)
                        except Exception:
                            pass
                return True
        except Exception:
            pass
        return False

    def _check_progress(self, state: Dict[str, Any], stop_event=None) -> SearchStatus:
        """
        Check live Bing search progress using in-browser /api/getuserinfo?type=1 first
        (minimal latency, zero /earn DOM reload), falling back to inspector.get_search_status_only()
        on the helper rewards_tab so search_tab stays cleanly on bing.com.
        """
        if stop_event and stop_event.is_set():
            return SearchStatus(current=0, max_points=0, pts_per_search=3, source="stopped")

        # 1. Try inspector's dedicated API helper once (with stop_event forwarded)
        api_method = getattr(self.inspector, "get_search_status_via_api", None)
        if callable(api_method):
            def _call_api():
                try:
                    return api_method(stop_event=stop_event)
                except TypeError:
                    return api_method()

            try:
                cur_url = (self.driver.current_url or "").lower()
                if "rewards.bing.com" in cur_url:
                    st = _call_api()
                    if _is_valid_search_status(st):
                        return st
                else:
                    st = self._run_on_rewards_tab(state, _call_api, stop_event=stop_event)
                    if _is_valid_search_status(st):
                        return st
            except Exception:
                if stop_event and stop_event.is_set():
                    return SearchStatus(current=0, max_points=0, pts_per_search=3, source="stopped")
        else:
            # Only invoke fetch_getuserinfo_in_browser directly when inspector lacks get_search_status_via_api
            try:
                from app.engine.rewards_api import fetch_getuserinfo_in_browser  # type: ignore
            except Exception:
                fetch_getuserinfo_in_browser = None

            if callable(fetch_getuserinfo_in_browser):
                try:
                    def _call_in_browser():
                        raw = fetch_getuserinfo_in_browser(self.driver, stop_event=stop_event)
                        return _parse_pc_search_from_getuserinfo(raw)

                    st = self._run_on_rewards_tab(state, _call_in_browser, stop_event=stop_event)
                    if _is_valid_search_status(st):
                        return st
                except Exception:
                    if stop_event and stop_event.is_set():
                        return SearchStatus(current=0, max_points=0, pts_per_search=3, source="stopped")

        if stop_event and stop_event.is_set():
            return SearchStatus(current=0, max_points=0, pts_per_search=3, source="stopped")

        # 2. Fallback to inspector's DOM status check ON rewards_tab so search_tab is not hijacked
        def _call_dom_fallback():
            try:
                return self.inspector.get_search_status_only(stop_event=stop_event)
            except TypeError:
                return self.inspector.get_search_status_only()

        try:
            st = self._run_on_rewards_tab(state, _call_dom_fallback, stop_event=stop_event)
            if st is None:
                st = _call_dom_fallback()
        except Exception:
            if stop_event and stop_event.is_set():
                return SearchStatus(current=0, max_points=0, pts_per_search=3, source="stopped")
            raise

        if state.get("search_tab"):
            try:
                if state["search_tab"] in self.driver.window_handles:
                    self.driver.switch_to.window(state["search_tab"])
            except Exception:
                pass
        return st

    def _run_on_rewards_tab(self, state: Dict[str, Any], fn, stop_event=None):
        """
        Run `fn()` on a rewards.bing.com origin tab (reusing a single helper tab across
        mini-batches to avoid reloading Bing search tab or /earn DOM), then restore focus.
        """
        if stop_event and stop_event.is_set():
            return None

        try:
            cur_url = (self.driver.current_url or "").lower()
        except Exception:
            if stop_event and stop_event.is_set():
                return None
            cur_url = ""

        if "rewards.bing.com" in cur_url:
            return fn()

        try:
            orig_tab = self.driver.current_window_handle
            handles = list(self.driver.window_handles)
        except Exception:
            if stop_event and stop_event.is_set():
                return None
            # Mocked or minimal driver without window handles: just invoke directly
            return fn()

        if not orig_tab or not handles:
            return fn()

        rewards_tab = state.get("rewards_tab")
        if rewards_tab not in handles:
            rewards_tab = None
            state["rewards_tab"] = None

        try:
            if rewards_tab is None:
                before = set(handles)
                self.driver.execute_script("window.open(arguments[0], '_blank');", DASHBOARD_URL)
                if interruptible_sleep(0.8, stop_event):
                    return None
                new_ws = [h for h in self.driver.window_handles if h not in before]
                if not new_ws:
                    return None
                rewards_tab = new_ws[0]
                state["rewards_tab"] = rewards_tab
                self.driver.switch_to.window(rewards_tab)
                wait_for_document_ready(self.driver, 15, stop_event=stop_event)
                if interruptible_sleep(1.0, stop_event):
                    return None
            else:
                self.driver.switch_to.window(rewards_tab)
                if "rewards.bing.com" not in (self.driver.current_url or "").lower():
                    self.driver.get(DASHBOARD_URL)
                    wait_for_document_ready(self.driver, 15, stop_event=stop_event)
            if stop_event and stop_event.is_set():
                return None
            return fn()
        finally:
            if not (stop_event and stop_event.is_set()):
                try:
                    if orig_tab in self.driver.window_handles:
                        self.driver.switch_to.window(orig_tab)
                except Exception:
                    pass

    def _close_rewards_tab(self, state: Dict[str, Any], stop_event=None) -> None:
        rewards_tab = state.get("rewards_tab")
        if not rewards_tab:
            return
        if not (stop_event and stop_event.is_set()):
            try:
                handles = list(self.driver.window_handles)
                if rewards_tab in handles and len(handles) > 1:
                    self.driver.switch_to.window(rewards_tab)
                    self.driver.close()
                    remaining = list(self.driver.window_handles)
                    if remaining:
                        target = state.get("search_tab")
                        self.driver.switch_to.window(target if target in remaining else remaining[0])
            except Exception:
                pass
        state["rewards_tab"] = None

    def perform_searches(
        self,
        min_delay: float = 20.0,
        max_delay: float = 45.0,
        stop_event=None,
        pre_search_status: Optional[SearchStatus] = None,
        account_id: Optional[str] = None,
        locale: str = "zh-cn",
    ) -> Dict[str, Any]:
        tab_state: Dict[str, Any] = {"rewards_tab": None, "search_tab": None}
        cur = 0
        max_pts = 0
        total_run = 0
        cooldown = False

        if stop_event and stop_event.is_set():
            logger.info("必应搜索已响应停止信号，跳过执行。", "search")
            return {"current": 0, "max": 0, "completed": False, "searches_run": 0, "cooldown": False}

        try:
            tab_state["search_tab"] = self.driver.current_window_handle
        except Exception:
            pass

        acc_id = (
            account_id
            or (getattr(self.inspector, "account", None) or {}).get("id")
            or "default"
        )

        # Ensure sensible delay bounds
        low_delay = max(1.0, float(min_delay))
        high_delay = max(low_delay, float(max_delay))

        try:
            if _is_valid_search_status(pre_search_status):
                status = pre_search_status
                logger.info(
                    f"复用起始搜索额度快照 ({status.source}): {status.current}/{status.max_points} 分",
                    "search",
                )
            else:
                logger.info("正在获取微软实时必应搜索额度...", "search")
                status = self._check_progress(tab_state, stop_event=stop_event)

            if stop_event and stop_event.is_set():
                logger.info("必应搜索已响应停止信号，安全退出。", "search")
                return {"current": cur, "max": max_pts, "completed": False, "searches_run": 0, "cooldown": False}

            cur = int(getattr(status, "current", 0) or 0)
            max_pts = int(getattr(status, "max_points", 0) or 0)
            pts_per_search = max(1, int(getattr(status, "pts_per_search", 3) or 3))

            if not _is_valid_search_status(status):
                logger.warn("未能读取到有效必应搜索上限，暂跳过盲搜以免无效请求。", "search")
                return {
                    "current": cur,
                    "max": max_pts,
                    "completed": False,
                    "searches_run": 0,
                    "cooldown": False,
                }

            logger.info(f"微软官方实时搜索积分: {cur}/{max_pts} 分", "search")
            if cur >= max_pts:
                logger.success(f"今日必应搜索已达满额 ({cur}/{max_pts} 分)，无需重复搜索！", "search")
                return {
                    "current": cur,
                    "max": max_pts,
                    "completed": True,
                    "searches_run": 0,
                    "cooldown": False,
                }

            no_gain_rounds = 0

            # Navigate to bing.com once before typing queries into #sb_form_q
            self._ensure_on_bing(stop_event=stop_event)

            # Small verified mini-batches (3-4 searches per batch, up to 12 batches)
            for round_idx in range(12):
                if stop_event and stop_event.is_set():
                    break
                remaining_pts = max_pts - cur
                if remaining_pts <= 0:
                    break

                needed = max(1, math.ceil(remaining_pts / pts_per_search))
                batch_cap = random.choice([3, 4])
                batch_size = min(needed, batch_cap)

                try:
                    batch_keywords = get_search_keywords(
                        account_id=acc_id,
                        count=batch_size,
                        locale=locale,
                        stop_event=stop_event,
                    )
                except TypeError:
                    batch_keywords = get_search_keywords(
                        account_id=acc_id,
                        count=batch_size,
                        locale=locale,
                    )
                if stop_event and stop_event.is_set():
                    break
                logger.info(
                    f"第 {round_idx + 1} 批微搜索: 距离满分还差 {remaining_pts} 分，本批执行 {len(batch_keywords)} 次自然搜索...",
                    "search",
                )

                executed_in_batch = 0
                for idx, kw in enumerate(batch_keywords):
                    if stop_event and stop_event.is_set():
                        break
                    logger.info(f"[{idx + 1}/{len(batch_keywords)}] 搜索: {kw}", "search")
                    try:
                        ok = self._type_and_submit_query(kw, stop_event=stop_event)
                        if not ok or (stop_event and stop_event.is_set()):
                            break
                        executed_in_batch += 1
                        total_run += 1

                        simulate_scroll(self.driver, steps=random.randint(2, 4), stop_event=stop_event)
                        if stop_event and stop_event.is_set():
                            break
                        self._maybe_click_organic_result(stop_event=stop_event)
                        if stop_event and stop_event.is_set():
                            break
                        if human_sleep(low_delay, high_delay, stop_event):
                            break
                    except Exception as e:
                        if stop_event and stop_event.is_set():
                            logger.info("必应搜索已响应停止信号，安全中止。", "search")
                            break
                        logger.warn(f"搜索请求异常: {e}", "search")
                        if human_sleep(3.0, 6.0, stop_event):
                            break

                if stop_event and stop_event.is_set():
                    break
                if executed_in_batch == 0:
                    break

                # Verify real progress via in-browser API (with DOM fallback)
                prev_cur = cur
                new_status = self._check_progress(tab_state, stop_event=stop_event)
                if stop_event and stop_event.is_set():
                    break
                if _is_valid_search_status(new_status):
                    cur = int(new_status.current)
                    max_pts = int(new_status.max_points)
                logger.info(f"批次后实时核验: {cur}/{max_pts} 分", "search")

                if cur >= max_pts:
                    break

                # CRITICAL anti-cooldown guard: stop immediately on FIRST zero-gain batch!
                if cur <= prev_cur:
                    no_gain_rounds += 1
                    if no_gain_rounds >= 1:
                        cooldown = True
                        logger.warn(
                            "检测到本批搜索积分无增长（触发必应 15 分钟搜索冷却保护），立即停止搜索以避免风控，等待后续重试。",
                            "search",
                        )
                        break
                else:
                    no_gain_rounds = 0

            if stop_event and stop_event.is_set():
                logger.info(f"必应搜索已手动停止 (已执行 {total_run} 次)。", "search")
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
        except Exception as e:
            if stop_event and stop_event.is_set():
                logger.info(f"必应搜索已响应停止信号并退出 (已执行 {total_run} 次)。", "search")
                return {
                    "current": cur,
                    "max": max_pts,
                    "completed": max_pts > 0 and cur >= max_pts,
                    "searches_run": total_run,
                    "cooldown": cooldown,
                }
            raise
        finally:
            self._close_rewards_tab(tab_state, stop_event=stop_event)
