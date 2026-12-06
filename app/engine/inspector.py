# -*- coding: utf-8 -*-
"""
Real-time Microsoft Rewards status inspector.
Primary fast path uses same-origin in-browser fetch('/api/getuserinfo?type=1') (~200ms,
locale-independent), falling back cleanly to bilingual (CN/EN) DOM scraping only for
web-only fields (e.g. claimable_points / edge_browse_tile) or if the API fetch fails.
All waits honor optional stop_event for sub-second cancellation.
"""

from __future__ import annotations

import inspect
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from app.config import (
    atomic_write_json,
    get_mobile_oauth_file,
    get_snapshot_file,
    resolve_profile_dir,
)
from app.engine.browser import simulate_scroll, wait_for_document_ready
from app.engine.rewards_api import (
    compute_missing_tasks,
    countries_mismatch,
    fetch_getuserinfo_in_browser,
    infer_web_country,
    normalize_country_code,
    parse_getuserinfo_to_snapshot,
    parse_search_status_from_getuserinfo,
    save_web_cookies_from_driver,
)
from app.logger import logger
from app.models import (
    CardTask,
    DailySnapshot,
    EdgeBrowseStatus,
    MobileCheckInStatus,
    SearchStatus,
)

DASHBOARD_URL = "https://rewards.bing.com/dashboard"
EARN_URL = "https://rewards.bing.com/earn"


def _sleep_interruptible(seconds: float, stop_event=None) -> bool:
    """
    Sleep up to `seconds`, waking immediately if stop_event is set.
    Returns True if interrupted by stop_event, False if full duration elapsed.
    """
    dur = max(0.0, float(seconds))
    if stop_event is not None:
        if stop_event.is_set():
            return True
        if dur <= 0:
            return False
        if hasattr(stop_event, "wait"):
            return bool(stop_event.wait(dur))
    if dur > 0:
        time.sleep(dur)
    return bool(stop_event and stop_event.is_set())


def _call_with_stop_event(fn, *args, stop_event=None, **kwargs):
    """Forward stop_event only if target helper declares a stop_event parameter."""
    if stop_event is not None:
        try:
            params = inspect.signature(fn).parameters
            if "stop_event" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                kwargs["stop_event"] = stop_event
        except Exception:
            pass
    return fn(*args, **kwargs)


def get_search_status_via_api(driver, stop_event=None) -> Optional[SearchStatus]:
    """
    Fast, locale-independent in-browser API search counter lookup (~200ms).
    Returns SearchStatus(source='api_getuserinfo') when driver is on rewards.bing.com,
    or None if unavailable or stopped.
    """
    if stop_event and stop_event.is_set():
        return None
    web_data = fetch_getuserinfo_in_browser(driver, stop_event=stop_event)
    if not web_data:
        return None
    return parse_search_status_from_getuserinfo(web_data)


class RewardsInspector:
    def __init__(self, driver, account: Optional[Dict[str, Any]] = None, stop_event=None):
        self.driver = driver
        self.account = account or {}
        self.stop_event = stop_event
        self._last_dashboard_nav_ts: float = 0.0

    def _ev(self, stop_event=None):
        return stop_event if stop_event is not None else self.stop_event

    def _stopped(self, stop_event=None) -> bool:
        ev = self._ev(stop_event)
        return bool(ev and ev.is_set())

    def export_web_cookies(self, stop_event=None) -> int:
        """Export active Rewards cookies from this driver via CDP into DPAPI storage."""
        ev = self._ev(stop_event)
        if not self.account or (ev and ev.is_set()):
            return 0
        return save_web_cookies_from_driver(self.driver, self.account, stop_event=ev)

    def is_logged_in(self, navigate: bool = True, stop_event=None) -> bool:
        ev = self._ev(stop_event)
        if ev and ev.is_set():
            return False
        try:
            if navigate:
                self.driver.get(DASHBOARD_URL)
                self._last_dashboard_nav_ts = time.monotonic()
                if ev and ev.is_set():
                    return False
                _call_with_stop_event(wait_for_document_ready, self.driver, 15, stop_event=ev)
                if _sleep_interruptible(2.5, ev):
                    return False
            cur = (self.driver.current_url or "").lower()
            if "login.live.com" in cur or "signin" in cur or "login.microsoftonline.com" in cur:
                return False
            return "rewards.bing.com" in cur
        except Exception:
            if ev and ev.is_set():
                return False
            raise

    def wait_for_interactive_login(self, timeout_sec: int = 240, stop_event=None) -> bool:
        ev = self._ev(stop_event)
        if ev and ev.is_set():
            return False
        try:
            self.driver.get(DASHBOARD_URL)
        except Exception:
            if ev and ev.is_set():
                return False
            raise

        end = time.time() + max(1.0, float(timeout_sec))
        while time.time() < end:
            if ev and ev.is_set():
                return False
            try:
                cur = (self.driver.current_url or "").lower()
            except Exception:
                if ev and ev.is_set():
                    return False
                return False
            if "rewards.bing.com" in cur and "login." not in cur and "signin" not in cur:
                if _sleep_interruptible(2.5, ev):
                    return False
                self.export_web_cookies(stop_event=ev)
                return True
            if _sleep_interruptible(0.5, ev):
                return False
        return False

    def get_search_status_via_api(self, stop_event=None) -> Optional[SearchStatus]:
        """Fetch live search counters via in-browser fetch('/api/getuserinfo?type=1')."""
        return get_search_status_via_api(self.driver, stop_event=self._ev(stop_event))

    def _expand_dashboard_sections(self, stop_event=None) -> bool:
        """Expand collapsed '每日活动 (Daily Set)' and '活动 (Activities)' accordions on /dashboard."""
        ev = self._ev(stop_event)
        if ev and ev.is_set():
            return False
        try:
            toggled = self.driver.execute_script(
                r"""
                let clicked = 0;
                const h2s = Array.from(document.querySelectorAll('h2'));
                for (const h of h2s) {
                    const t = (h.innerText || h.textContent || '').trim();
                    const low = t.toLowerCase();
                    if (t.startsWith('每日活动') || low.startsWith('daily set') ||
                        t.startsWith('活动') || low.startsWith('activities')) {
                        const selfBtn = h.closest('button[aria-expanded="false"]');
                        const p1Btn = h.parentElement ? h.parentElement.querySelector('button[aria-expanded="false"]') : null;
                        const p2Btn = h.closest('div') && h.closest('div').parentElement
                            ? h.closest('div').parentElement.querySelector('button[aria-expanded="false"]')
                            : null;
                        const target = selfBtn || p1Btn || p2Btn;
                        if (target) {
                            target.click();
                            clicked++;
                        }
                    }
                }
                for (const b of document.querySelectorAll('button[aria-label="每日活动"][aria-expanded="false"], button[aria-label="活动"][aria-expanded="false"], button[aria-label="Daily Set"][aria-expanded="false"], button[aria-label="Activities"][aria-expanded="false"]')) {
                    b.click();
                    clicked++;
                }
                return clicked > 0;
                """
            )
            return bool(toggled)
        except Exception:
            return False

    def _read_dashboard_web_extras(self, stop_event=None) -> Dict[str, Any]:
        """
        Lightweight, non-navigating DOM read on the already-loaded /dashboard page
        to extract web-only fields (claimablePoints, edgeBrowse tile, mobileApp tile,
        accountName, streakDays) without extra page loads.
        Expands collapsed '活动'/'Activities' accordions first so Edge/Mobile tiles are visible.
        """
        ev = self._ev(stop_event)
        if ev and ev.is_set():
            return {}
        try:
            if self._expand_dashboard_sections(stop_event=ev):
                if _sleep_interruptible(0.8, ev):
                    return {}
            raw = self.driver.execute_script(
                r"""
                const result = {
                    accountName: '',
                    totalPoints: 0,
                    streakDays: 0,
                    claimablePoints: 0,
                    pageLang: (document.documentElement && document.documentElement.lang) || '',
                    hasChineseUi: false,
                    activities: {
                        bingSearch: null,
                        dailySet: null,
                        edgeBrowse: null,
                        mobileApp: null
                    }
                };
                const bodyText = (document.body && document.body.innerText) || '';
                result.hasChineseUi = /(?:可用积分|每日活动|必应搜索|移动应用)/.test(bodyText);
                const btns = Array.from(document.querySelectorAll('button, a, div[role="button"]'));

                for (const b of btns) {
                    const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    if ((t.includes('会员') || t.includes('Member') || t.includes('Level')) && t.length < 120) {
                        const lines = (b.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
                        if (lines.length > 0 && !lines[0].includes('会员') && !/^Level\s*\d/i.test(lines[0])) {
                            result.accountName = lines[0];
                            break;
                        }
                    }
                }

                const claimBtn = btns.find(b => {
                    const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    return (t.includes('可领取') || t.includes('领取积分') || t.toLowerCase().includes('claim')) && /\d+/.test(t) && t.length < 45 && b.children.length <= 5;
                });
                if (claimBtn) {
                    const m = (claimBtn.innerText || '').match(/(\d+)/);
                    if (m) result.claimablePoints = parseInt(m[1], 10) || 0;
                }

                const streakBtn = btns.find(b => {
                    const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    return (t.includes('每日连续打卡') || t.toLowerCase().includes('daily streak')) && /\d+/.test(t) && t.length < 50;
                });
                if (streakBtn) {
                    const m = (streakBtn.innerText || '').match(/(\d+)/);
                    if (m) result.streakDays = parseInt(m[1], 10) || 0;
                }
                if (!result.streakDays) {
                    const sm = bodyText.match(/(?:每日连续打卡|连续打卡|Daily\s*streak)[^\d]*(\d+)\s*(?:天|days?)?/i);
                    if (sm) result.streakDays = parseInt(sm[1], 10) || 0;
                }

                for (const b of btns) {
                    const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    if (!t || t.length > 90) continue;

                    let m = t.match(/^(?:必应\s*搜索|Bing\s*search(?:es)?)[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/i);
                    if (m && !result.activities.bingSearch) {
                        result.activities.bingSearch = {
                            current: parseInt(m[1], 10),
                            target: parseInt(m[2], 10),
                            streak: m[3] ? parseInt(m[3], 10) : 0
                        };
                        continue;
                    }
                    m = t.match(/^(?:每日活动\s*活动|Daily\s*set\s*(?:activities?)?)[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/i);
                    if (m && !result.activities.dailySet) {
                        result.activities.dailySet = {
                            current: parseInt(m[1], 10),
                            target: parseInt(m[2], 10),
                            streak: m[3] ? parseInt(m[3], 10) : 0
                        };
                        continue;
                    }
                    m = t.match(/^(?:Microsoft Edge|Browse with Edge)\s*(?:分钟|min(?:utes)?)[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/i);
                    if (m && !result.activities.edgeBrowse) {
                        result.activities.edgeBrowse = {
                            current: parseInt(m[1], 10),
                            target: parseInt(m[2], 10),
                            streak: m[3] ? parseInt(m[3], 10) : 0
                        };
                        continue;
                    }
                    m = t.match(/^(?:移动应用|Bing\s*app|Mobile\s*app)\s*(?:签到|check-?in)[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/i);
                    if (m && !result.activities.mobileApp) {
                        result.activities.mobileApp = {
                            current: parseInt(m[1], 10),
                            target: parseInt(m[2], 10),
                            streak: m[3] ? parseInt(m[3], 10) : 0
                        };
                        continue;
                    }
                }
                return result;
                """
            )
            return raw or {}
        except Exception:
            return {}

    def _parse_dashboard(self, stop_event=None, force_reload: bool = False) -> Dict[str, Any]:
        ev = self._ev(stop_event)
        if ev and ev.is_set():
            return {}
        try:
            if force_reload or "rewards.bing.com/dashboard" not in (self.driver.current_url or "").lower():
                self.driver.get(DASHBOARD_URL)
                self._last_dashboard_nav_ts = time.monotonic()
                if ev and ev.is_set():
                    return {}
                _call_with_stop_event(wait_for_document_ready, self.driver, 15, stop_event=ev)
                if _sleep_interruptible(3.0, ev):
                    return {}
            else:
                if _sleep_interruptible(0.8, ev):
                    return {}

            # Ensure BOTH "每日活动 (Daily Set)" and "活动 (Activities)" sections are expanded if collapsed
            try:
                toggled = self._expand_dashboard_sections(stop_event=ev)
                if toggled and _sleep_interruptible(1.0, ev):
                    return {}
            except Exception:
                if ev and ev.is_set():
                    return {}

            if ev and ev.is_set():
                return {}
            _call_with_stop_event(simulate_scroll, self.driver, steps=2, stop_event=ev)
            if ev and ev.is_set():
                return {}

            raw = self.driver.execute_script(
                r"""
                const result = {
                    accountName: '',
                    totalPoints: 0,
                    streakDays: 0,
                    claimablePoints: 0,
                    pageLang: (document.documentElement && document.documentElement.lang) || '',
                    hasChineseUi: false,
                    dailySetCards: [],
                    activities: {
                        bingSearch: null,
                        dailySet: null,
                        edgeBrowse: null,
                        mobileApp: null
                    }
                };

                const bodyText = document.body.innerText || '';
                result.hasChineseUi = /(?:可用积分|每日活动|必应搜索|移动应用)/.test(bodyText);

                // 1. Account name from profile button or header
                const btns = Array.from(document.querySelectorAll('button, a, div[role="button"]'));
                for (const b of btns) {
                    const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    if ((t.includes('会员') || t.includes('Member') || t.includes('Level')) && t.length < 120) {
                        const lines = (b.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
                        if (lines.length > 0 && !lines[0].includes('会员') && !/^Level\s*\d/i.test(lines[0])) {
                            result.accountName = lines[0];
                            break;
                        }
                    }
                }

                // 2. Total available points (bilingual CN + EN)
                const availLink = btns.find(b => {
                    const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    return (t.startsWith('可用积分') || /^Available\s*points/i.test(t)) && t.length < 60;
                });
                if (availLink) {
                    const m = (availLink.innerText || '').match(/([\d,]+)/);
                    if (m) result.totalPoints = parseInt(m[1].replace(/,/g, ''), 10) || 0;
                }
                if (!result.totalPoints) {
                    const m = bodyText.match(/(?:可用积分|Available\s*points)[^\d]*([\d,]+)/i);
                    if (m) result.totalPoints = parseInt(m[1].replace(/,/g, ''), 10) || 0;
                }

                // 3. Claimable points (bilingual CN + EN)
                const claimBtn = btns.find(b => {
                    const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    return (t.includes('可领取') || t.includes('领取积分') || t.toLowerCase().includes('claim')) && /\d+/.test(t) && t.length < 45 && b.children.length <= 5;
                });
                if (claimBtn) {
                    const m = (claimBtn.innerText || '').match(/(\d+)/);
                    if (m) result.claimablePoints = parseInt(m[1], 10) || 0;
                }

                // 4. Streak days (bilingual CN + EN)
                const streakBtn = btns.find(b => {
                    const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    return (t.includes('每日连续打卡') || t.toLowerCase().includes('daily streak')) && /\d+/.test(t) && t.length < 50;
                });
                if (streakBtn) {
                    const m = (streakBtn.innerText || '').match(/(\d+)/);
                    if (m) result.streakDays = parseInt(m[1], 10) || 0;
                }
                if (!result.streakDays) {
                    const sm = bodyText.match(/(?:每日连续打卡|连续打卡|Daily\s*streak)[^\d]*(\d+)\s*(?:天|days?)?/i);
                    if (sm) result.streakDays = parseInt(sm[1], 10) || 0;
                }

                // 5. Activity tiles under "活动" / "Activities" section (bilingual)
                const tileEls = Array.from(document.querySelectorAll('button, div[role="button"], a'));
                for (const b of tileEls) {
                    const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    if (!t || t.length > 90) continue;

                    let m = t.match(/^(?:必应\s*搜索|Bing\s*search(?:es)?)[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/i);
                    if (m && !result.activities.bingSearch) {
                        result.activities.bingSearch = {
                            current: parseInt(m[1], 10),
                            target: parseInt(m[2], 10),
                            streak: m[3] ? parseInt(m[3], 10) : 0
                        };
                        continue;
                    }
                    m = t.match(/^(?:每日活动\s*活动|Daily\s*set\s*(?:activities?)?)[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/i);
                    if (m && !result.activities.dailySet) {
                        result.activities.dailySet = {
                            current: parseInt(m[1], 10),
                            target: parseInt(m[2], 10),
                            streak: m[3] ? parseInt(m[3], 10) : 0
                        };
                        continue;
                    }
                    m = t.match(/^(?:Microsoft Edge|Browse with Edge)\s*(?:分钟|min(?:utes)?)[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/i);
                    if (m && !result.activities.edgeBrowse) {
                        result.activities.edgeBrowse = {
                            current: parseInt(m[1], 10),
                            target: parseInt(m[2], 10),
                            streak: m[3] ? parseInt(m[3], 10) : 0
                        };
                        continue;
                    }
                    m = t.match(/^(?:移动应用|Bing\s*app|Mobile\s*app)\s*(?:签到|check-?in)[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/i);
                    if (m && !result.activities.mobileApp) {
                        result.activities.mobileApp = {
                            current: parseInt(m[1], 10),
                            target: parseInt(m[2], 10),
                            streak: m[3] ? parseInt(m[3], 10) : 0
                        };
                        continue;
                    }
                }

                // 6. Daily Set section cards strictly scoped under H2 "每日活动" / "Daily Set"
                const h2s = Array.from(document.querySelectorAll('h2'));
                const dailyH2 = h2s.find(h => {
                    const ht = (h.innerText || h.textContent || '').trim();
                    const low = ht.toLowerCase();
                    return ht.startsWith('每日活动') || low.startsWith('daily set');
                });
                if (dailyH2) {
                    const allEls = Array.from(document.querySelectorAll('h2, a[href], button, [role="link"], [role="button"]'));
                    let inDaily = false;
                    const seen = new Set();
                    const capturedEls = [];

                    const pushCardFromEl = (el, href) => {
                        const rawText = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();
                        const lines = rawText.split('\n').map(s => s.trim()).filter(Boolean);
                        let url = href || '';
                        if (url.startsWith('/')) url = 'https://rewards.bing.com' + url;

                        let title = lines.length > 0 ? lines[0] : '';
                        if (!title && url) {
                            try {
                                const u = new URL(url, location.origin);
                                const q = u.searchParams.get('q');
                                if (q) title = q.trim();
                            } catch (e) {}
                        }
                        if (!title) title = '每日活动';
                        if (seen.has(title) && (!url || seen.has(url))) return false;
                        seen.add(title);
                        if (url) seen.add(url);

                        const fullText = rawText.replace(/\s+/g, ' ').trim();
                        let pts = 0;
                        const pm = fullText.match(/\+\s*(\d+)/) || fullText.match(/\b(\d+)\s*(?:已完成|Completed)?\s*$/i);
                        if (pm) pts = parseInt(pm[1], 10);
                        if (!pts && /dailyset|rewards/i.test(url)) pts = 10;

                        const hasCheck = el.innerHTML.includes('CheckMark') ||
                                         el.innerHTML.includes('viewBox="0 0 7 6"') ||
                                         /(?:^|\s)已完成(?:\s|$)/i.test(fullText) ||
                                         /(?:^|\s)Completed(?:\s|$)/i.test(fullText);
                        const locked = /未解锁|locked|仅限|app\s*only/i.test(fullText);

                        capturedEls.push(el);
                        result.dailySetCards.push({
                            title,
                            points: pts,
                            completed: hasCheck,
                            locked,
                            url
                        });
                        return true;
                    };

                    // First pass: capture classic a[href] cards inside the Daily Set section
                    const sectionInteractive = [];
                    for (const el of allEls) {
                        if (el.tagName === 'H2') {
                            if (el === dailyH2) { inDaily = true; continue; }
                            if (inDaily) break;
                            continue;
                        }
                        if (!inDaily) continue;
                        if (el.tagName === 'A') {
                            const href = el.getAttribute('href') || '';
                            if (href.includes('/redeem')) {
                                continue;
                            }
                            if (!href || href.startsWith('javascript:') || href === '#') {
                                sectionInteractive.push(el);
                                continue;
                            }
                            pushCardFromEl(el, href);
                            if (result.dailySetCards.length >= 3) break;
                        } else {
                            sectionInteractive.push(el);
                        }
                    }

                    // Second pass: if fewer than 3 cards were found (e.g. button/modal/inline Daily Poll card),
                    // capture non-link interactive cards within the Daily Set section
                    if (result.dailySetCards.length < 3) {
                        for (const el of sectionInteractive) {
                            if (result.dailySetCards.length >= 3) break;
                            if (capturedEls.some(c => c === el || c.contains(el) || el.contains(c))) continue;
                            if (el.hasAttribute('aria-expanded')) continue;
                            const aria = (el.getAttribute('aria-label') || '').trim();
                            if (/^(每日活动|活动|daily set|activities|next|previous|上一页|下一页|向左|向右|关闭|close)$/i.test(aria)) continue;

                            const rawText = (el.innerText || el.textContent || '').trim();
                            const fullText = rawText.replace(/\s+/g, ' ').trim();
                            if (!fullText || fullText.length < 2 || fullText.length > 220) continue;
                            if (/^(每日活动|daily set|查看更多|see more|展开|收起|上一页|下一页)$/i.test(fullText)) continue;

                            const lines = rawText.split('\n').map(s => s.trim()).filter(Boolean);
                            const looksLikeCard = /\+\s*\d+/.test(fullText) ||
                                                  /(?:已完成|Completed|投票|Poll|问答|Quiz|测验)/i.test(fullText) ||
                                                  (lines.length >= 2 && /\b\d{1,3}\b/.test(lines[lines.length - 1]));
                            if (!looksLikeCard) continue;

                            pushCardFromEl(el, '');
                        }
                    }
                }

                return result;
                """
            )
            return raw or {}
        except Exception:
            if ev and ev.is_set():
                return {}
            raise

    def _parse_earn_page(
        self,
        include_search_breakdown: bool = True,
        stop_event=None,
        force_reload: bool = False,
    ) -> Dict[str, Any]:
        ev = self._ev(stop_event)
        if ev and ev.is_set():
            return {"earn": {}, "breakdown": None}
        try:
            if force_reload or "rewards.bing.com/earn" not in (self.driver.current_url or "").lower():
                self.driver.get(EARN_URL)
                if ev and ev.is_set():
                    return {"earn": {}, "breakdown": None}
                _call_with_stop_event(wait_for_document_ready, self.driver, 15, stop_event=ev)
                if _sleep_interruptible(3.2, ev):
                    return {"earn": {}, "breakdown": None}
            else:
                if _sleep_interruptible(0.8, ev):
                    return {"earn": {}, "breakdown": None}

            self.driver.execute_script(
                r"""
                const h2s = Array.from(document.querySelectorAll('h2'));
                const earnH2 = h2s.find(h => {
                    const t = (h.innerText || '').trim().toLowerCase();
                    return t === '日常任务' || t === 'more activities' || t === 'daily tasks';
                });
                if (earnH2) {
                    const headerBar = earnH2.closest('div');
                    const toggleBtn = headerBar ? headerBar.querySelector('button[aria-expanded="false"]') : null;
                    if (toggleBtn) toggleBtn.click();
                }
                """
            )
            if _sleep_interruptible(0.8, ev):
                return {"earn": {}, "breakdown": None}
            _call_with_stop_event(simulate_scroll, self.driver, steps=3, stop_event=ev)
            if ev and ev.is_set():
                return {"earn": {}, "breakdown": None}

            earn_data = self.driver.execute_script(
                r"""
                const out = {
                    earnDailyProgressCurrent: 0,
                    earnDailyProgressMax: 0,
                    earnDailyCards: [],
                    punchCards: [],
                    streakTiles: {
                        bingSearch: null,
                        dailySet: null,
                        edgeBrowse: null,
                        mobileApp: null
                    }
                };

                // 1. Parse streak tiles on /earn (bilingual CN + EN)
                const btns = Array.from(document.querySelectorAll('button'));
                for (const b of btns) {
                    const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                    if (t.length > 180) continue;
                    const low = t.toLowerCase();
                    const dayMatch = t.match(/(?:第\s*(\d+)\s*天|day\s*(\d+)|(\d+)\s*days?)/i);
                    const daysVal = dayMatch ? parseInt(dayMatch[1] || dayMatch[2] || dayMatch[3], 10) : 0;

                    if (t.includes('必应搜索连续打卡') || low.includes('bing search streak') || low.includes('search with bing')) {
                        const m = t.match(/(?:搜索|search(?:es)?)[:：]?\s*(\d+)\s*\/\s*(\d+)/i);
                        if (m) out.streakTiles.bingSearch = { current: +m[1], target: +m[2], days: daysVal };
                    } else if (t.includes('每日连续打卡活动') || low.includes('daily set streak')) {
                        const m = t.match(/(?:活动|activit(?:y|ies))[:：]?\s*(\d+)\s*\/\s*(\d+)/i);
                        if (m) out.streakTiles.dailySet = { current: +m[1], target: +m[2], days: daysVal };
                    } else if (t.includes('Edge 浏览连续打卡') || low.includes('browse with edge') || low.includes('edge browse')) {
                        const m = t.match(/(?:分钟|min(?:utes)?)[:：]?\s*(\d+)\s*\/\s*(\d+)/i);
                        if (m) out.streakTiles.edgeBrowse = { current: +m[1], target: +m[2], days: daysVal };
                    } else if (t.includes('必应应用连续打卡') || low.includes('bing app') || low.includes('mobile app')) {
                        const m = t.match(/(?:签到|check-?in)[:：]?\s*(\d+)\s*\/\s*(\d+)/i);
                        if (m) out.streakTiles.mobileApp = { current: +m[1], target: +m[2], days: daysVal };
                    }
                }

                // 2. Walk H2 sections on /earn (bilingual CN + EN)
                const h2s = Array.from(document.querySelectorAll('h2'));
                const isQuestHeader = (txt) => {
                    const low = txt.toLowerCase();
                    return txt === '任务' || low === 'quests' || low === 'punch cards' || low.startsWith('punch card');
                };
                const isDailyHeader = (txt) => {
                    const low = txt.toLowerCase();
                    return txt === '日常任务' || low === 'more activities' || low === 'daily tasks' || low === 'daily activities';
                };
                const dailyH2 = h2s.find(h => isDailyHeader((h.innerText || '').trim()));

                if (dailyH2) {
                    let p = dailyH2.parentElement;
                    for (let i = 0; i < 3 && p; i++) {
                        const m = (p.innerText || '').match(/(?:日常任务|More\s*activities|Daily\s*tasks)\s*(\d+)\s*\/\s*(\d+)/i);
                        if (m) {
                            out.earnDailyProgressCurrent = parseInt(m[1], 10);
                            out.earnDailyProgressMax = parseInt(m[2], 10);
                            break;
                        }
                        p = p.parentElement;
                    }
                }

                const stream = Array.from(document.querySelectorAll('h2, a[href]'));
                let section = '';
                const seenDaily = new Set();
                const seenPunch = new Set();

                for (const el of stream) {
                    if (el.tagName === 'H2') {
                        const txt = (el.innerText || '').trim();
                        if (isQuestHeader(txt)) section = 'quest';
                        else if (isDailyHeader(txt)) section = 'earn_daily';
                        else if (section === 'quest' || section === 'earn_daily') section = 'other';
                        continue;
                    }
                    if (section !== 'quest' && section !== 'earn_daily') continue;

                    const href = el.getAttribute('href') || '';
                    if (!href || href.startsWith('javascript:')) continue;
                    const fullHref = href.startsWith('/') ? ('https://rewards.bing.com' + href) : href;
                    const fullText = (el.innerText || '').replace(/\s+/g, ' ').trim();
                    const lines = (el.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
                    if (!lines.length) continue;

                    if (href.includes('/redeem') || href.includes('/refer') || href.includes('rnoreward=1') || href.includes('microsoftstore.com')) {
                        continue;
                    }

                    if (section === 'quest') {
                        const title = lines.find(l => !/^(?:到期日期|Expires)/i.test(l) && !/^\+?\d+$/.test(l) && !/(?:个任务|tasks?)$/i.test(l)) || lines[0];
                        if (!title || seenPunch.has(title)) continue;
                        seenPunch.add(title);

                        const progMatch = fullText.match(/(\d+)\s*(?:\/|of)\s*(\d+)\s*(?:个?任务|tasks?|completed)?/i);
                        const ptsMatch = fullText.match(/\+\s*([\d,]+)/);
                        const locked = /桌面奖励应用|rewards\s*app\s*only|app\s*only|仅限.*应用|未解锁|locked/i.test(fullText + ' ' + href);
                        const completed = progMatch ? (parseInt(progMatch[1], 10) >= parseInt(progMatch[2], 10)) : /(?:已完成|Completed)/i.test(fullText);

                        out.punchCards.push({
                            title,
                            points: ptsMatch ? parseInt(ptsMatch[1].replace(/,/g, ''), 10) : 0,
                            completed,
                            locked,
                            isPunchCard: true,
                            progressText: progMatch ? `${progMatch[1]}/${progMatch[2]} 个任务` : '',
                            url: fullHref
                        });
                    } else if (section === 'earn_daily') {
                        const title = lines[0];
                        if (!title || seenDaily.has(title)) continue;

                        let points = 0;
                        const lastLine = lines[lines.length - 1];
                        const prevLine = lines.length >= 2 ? lines[lines.length - 2] : '';

                        if (/^\+\s*(\d+)$/.test(lastLine)) {
                            points = parseInt(lastLine.replace('+', '').trim(), 10);
                        } else if (/^(\d+)$/.test(lastLine)) {
                            points = parseInt(lastLine, 10);
                        } else if (/^(?:已完成|Completed)$/i.test(lastLine) && /^\+?\d+$/.test(prevLine)) {
                            points = parseInt(prevLine.replace('+', '').trim(), 10);
                        } else {
                            const pm = fullText.match(/\+\s*(\d+)\s*$/) || fullText.match(/\b(\d{1,3})\s*(?:已完成|Completed)$/i);
                            if (pm) points = parseInt(pm[1], 10);
                        }

                        if (!points || points <= 0 || points >= 300) continue;
                        seenDaily.add(title);

                        const hasCheck = el.innerHTML.includes('CheckMark') ||
                                         el.innerHTML.includes('viewBox="0 0 7 6"') ||
                                         /(?:^|\s)已完成(?:\s|$)/i.test(fullText) ||
                                         /(?:^|\s)Completed(?:\s|$)/i.test(fullText);
                        const locked = /未解锁|locked|仅限|app\s*only/i.test(fullText);

                        out.earnDailyCards.push({
                            title,
                            points,
                            completed: hasCheck,
                            locked,
                            isPunchCard: false,
                            url: fullHref
                        });
                    }
                }

                return out;
                """
            )

            search_breakdown = None
            if include_search_breakdown and not (ev and ev.is_set()):
                search_breakdown = self._read_points_breakdown_drawer(stop_event=ev)

            return {"earn": earn_data or {}, "breakdown": search_breakdown}
        except Exception:
            if ev and ev.is_set():
                return {"earn": {}, "breakdown": None}
            raise

    def _read_points_breakdown_drawer(self, stop_event=None) -> Optional[Dict[str, Any]]:
        """
        Click '积分明细' / 'Points breakdown' on /earn and read the REAL Bing search counter.
        Uses interruptible polling so stop_event cancels immediately.
        """
        ev = self._ev(stop_event)
        for _ in range(2):
            if ev and ev.is_set():
                return None
            try:
                clicked = self.driver.execute_script(
                    r"""
                    const els = Array.from(document.querySelectorAll('a, button, div[role="button"], span, p'));
                    for (const el of els) {
                        const t = (el.innerText || '').trim();
                        const low = t.toLowerCase();
                        if (t === '积分明细' || low === 'points breakdown' || t.startsWith('积分明细') || low.startsWith('points breakdown')) {
                            el.click();
                            return true;
                        }
                    }
                    return false;
                    """
                )
                if not clicked:
                    if _sleep_interruptible(1.5, ev):
                        return None
                    continue

                # Interruptible poll (replaces blocking WebDriverWait(8))
                deadline = time.monotonic() + 8.0
                drawer_ready = False
                while time.monotonic() < deadline:
                    if ev and ev.is_set():
                        return None
                    ready = self.driver.execute_script(
                        "return Array.from(document.querySelectorAll('[role=\"dialog\"], [class*=\"Drawer\" i], [class*=\"drawer\" i]')).some(x => /(?:必应搜索|Bing\\s*search|PC\\s*search)/i.test(x.innerText || ''));"
                    )
                    if ready:
                        drawer_ready = True
                        break
                    if _sleep_interruptible(0.25, ev):
                        return None

                if not drawer_ready:
                    continue

                if _sleep_interruptible(0.6, ev):
                    return None

                parsed = self.driver.execute_script(
                    r"""
                    const dialogs = Array.from(document.querySelectorAll('[role="dialog"], [class*="Drawer" i], [class*="drawer" i]'));
                    for (const dlg of dialogs) {
                        const txt = (dlg.innerText || '');
                        if (!/(?:必应搜索|Bing\s*search|PC\s*search)/i.test(txt)) continue;
                        const m = txt.match(/(?:必应搜索|Bing\s*search|PC\s*search)\s*[\r\n\s]*(\d+)\s*\/\s*(\d+)/i);
                        if (m) {
                            return {
                                current: parseInt(m[1], 10),
                                max: parseInt(m[2], 10),
                                raw: txt.slice(0, 600)
                            };
                        }
                    }
                    return null;
                    """
                )

                self.driver.execute_script(
                    r"""
                    const closeBtns = Array.from(document.querySelectorAll('[role="dialog"] button, button[aria-label="关闭"], button[aria-label="Close"]'));
                    for (const b of closeBtns) {
                        const t = (b.innerText || '').trim();
                        const aria = (b.getAttribute('aria-label') || '').trim();
                        if (t === '关闭' || t === 'Close' || t === '✕' || t === '×' || aria === '关闭' || aria === 'Close' || t === '') {
                            b.click();
                            break;
                        }
                    }
                    """
                )
                if _sleep_interruptible(0.5, ev):
                    return parsed if (parsed and parsed.get("max", 0) > 0) else None

                if parsed and parsed.get("max", 0) > 0:
                    return parsed
            except Exception:
                if ev and ev.is_set():
                    return None
                if _sleep_interruptible(1.0, ev):
                    return None
        return None

    def get_edge_browse_tile(self, stop_event=None, force_reload: bool = False) -> Optional[Dict[str, Any]]:
        """Read Edge 30-min browsing tile from /dashboard, falling back to /earn streakTiles."""
        ev = self._ev(stop_event)
        if ev and ev.is_set():
            return None
        dash = self._parse_dashboard(stop_event=ev, force_reload=force_reload)
        if ev and ev.is_set():
            return None
        tile = (dash.get("activities") or {}).get("edgeBrowse")
        if tile:
            return tile
        earn_bundle = self._parse_earn_page(include_search_breakdown=False, stop_event=ev, force_reload=force_reload)
        earn = earn_bundle.get("earn") or {}
        return (earn.get("streakTiles") or {}).get("edgeBrowse")

    def get_mobile_app_tile(self, stop_event=None) -> Optional[Dict[str, Any]]:
        """Read Mobile App check-in tile from /dashboard, falling back to /earn streakTiles."""
        ev = self._ev(stop_event)
        if ev and ev.is_set():
            return None
        dash = self._parse_dashboard(stop_event=ev)
        if ev and ev.is_set():
            return None
        tile = (dash.get("activities") or {}).get("mobileApp")
        if tile:
            return tile
        earn_bundle = self._parse_earn_page(include_search_breakdown=False, stop_event=ev)
        earn = earn_bundle.get("earn") or {}
        return (earn.get("streakTiles") or {}).get("mobileApp")

    def get_search_status_only(self, stop_event=None) -> SearchStatus:
        """
        Fast helper for BingSearcher to check real live search points.
        Tries in-browser fetch('/api/getuserinfo?type=1') first before falling back to DOM drawer.
        """
        ev = self._ev(stop_event)
        if ev and ev.is_set():
            return SearchStatus(current=0, max_points=0, pts_per_search=3, source="unknown")
        try:
            cur_url = (self.driver.current_url or "").lower()
            if "rewards.bing.com" not in cur_url:
                self.driver.get(DASHBOARD_URL)
                if ev and ev.is_set():
                    return SearchStatus(current=0, max_points=0, pts_per_search=3, source="unknown")
                _call_with_stop_event(wait_for_document_ready, self.driver, 15, stop_event=ev)
                if _sleep_interruptible(1.5, ev):
                    return SearchStatus(current=0, max_points=0, pts_per_search=3, source="unknown")

            api_status = self.get_search_status_via_api(stop_event=ev)
            if api_status and api_status.max_points > 0:
                return api_status
            if ev and ev.is_set():
                return SearchStatus(current=0, max_points=0, pts_per_search=3, source="unknown")

            if "rewards.bing.com/earn" not in (self.driver.current_url or "").lower():
                self.driver.get(EARN_URL)
                if ev and ev.is_set():
                    return SearchStatus(current=0, max_points=0, pts_per_search=3, source="unknown")
                _call_with_stop_event(wait_for_document_ready, self.driver, 15, stop_event=ev)
                if _sleep_interruptible(3.0, ev):
                    return SearchStatus(current=0, max_points=0, pts_per_search=3, source="unknown")

            bd = self._read_points_breakdown_drawer(stop_event=ev)
            if bd and bd.get("max", 0) > 0:
                return SearchStatus(
                    current=bd["current"],
                    max_points=bd["max"],
                    pts_per_search=3,
                    source="points_breakdown",
                )
            return SearchStatus(current=0, max_points=0, pts_per_search=3, source="unknown")
        except Exception:
            if ev and ev.is_set():
                return SearchStatus(current=0, max_points=0, pts_per_search=3, source="unknown")
            raise

    def _fetch_dapi_summary_best_effort(self, stop_event=None) -> Optional[Dict[str, Any]]:
        ev = self._ev(stop_event)
        if not self.account or (ev and ev.is_set()):
            return None
        try:
            from app.engine.mobile_checkin import fetch_dapi_summary

            return fetch_dapi_summary(self.account, stop_event=ev)
        except Exception:
            return None

    def _save_snapshot(self, snapshot: DailySnapshot) -> None:
        acc_id = self.account.get("id")
        if not acc_id:
            return
        try:
            atomic_write_json(get_snapshot_file(str(acc_id)), snapshot.to_dict())
        except Exception as e:
            logger.warn(f"保存状态快照失败: {e}", "inspector")

    def _empty_stopped_snapshot(self) -> DailySnapshot:
        acc_id = str(self.account.get("id") or "default")
        return DailySnapshot(
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            account_id=acc_id,
            account_email=str(self.account.get("email") or ""),
            account_name=str(self.account.get("name") or ""),
            notes=["stopped"],
        )

    def fetch_full_snapshot(
        self,
        save_cache: bool = True,
        stop_event=None,
        force_reload: Optional[bool] = None,
    ) -> DailySnapshot:
        ev = self._ev(stop_event)
        if ev and ev.is_set():
            return self._empty_stopped_snapshot()

        try:
            cur_url = (self.driver.current_url or "").lower()
            on_dashboard = "rewards.bing.com/dashboard" in cur_url
            recently_loaded = (
                self._last_dashboard_nav_ts > 0.0
                and (time.monotonic() - self._last_dashboard_nav_ts) < 8.0
            )
            should_nav_dashboard = (not on_dashboard) or (
                force_reload is True or (force_reload is None and not recently_loaded)
            )
            if should_nav_dashboard:
                self.driver.get(DASHBOARD_URL)
                self._last_dashboard_nav_ts = time.monotonic()
                if ev and ev.is_set():
                    return self._empty_stopped_snapshot()
                _call_with_stop_event(wait_for_document_ready, self.driver, 15, stop_event=ev)
                if _sleep_interruptible(2.5, ev):
                    return self._empty_stopped_snapshot()

            # Persist fresh CDP cookies whenever we have an active logged-in Rewards page
            self.export_web_cookies(stop_event=ev)
            if ev and ev.is_set():
                return self._empty_stopped_snapshot()

            # Primary fast path: in-browser getuserinfo API (~200ms, locale-independent)
            web_data = fetch_getuserinfo_in_browser(self.driver, stop_event=ev)
            if ev and ev.is_set():
                return self._empty_stopped_snapshot()

            if web_data:
                dapi_summary = self._fetch_dapi_summary_best_effort(stop_event=ev)
                if ev and ev.is_set():
                    return self._empty_stopped_snapshot()
                snapshot = parse_getuserinfo_to_snapshot(
                    web_data=web_data,
                    account=self.account,
                    dapi_summary=dapi_summary,
                )

                # Enrich web-only fields from current /dashboard DOM with ZERO extra page reloads
                if "rewards.bing.com/dashboard" in (self.driver.current_url or "").lower():
                    extras = self._read_dashboard_web_extras(stop_event=ev)
                    act = extras.get("activities") or {}

                    if extras.get("accountName") and not snapshot.account_name:
                        snapshot.account_name = extras["accountName"]
                    if extras.get("claimablePoints", 0) > 0:
                        snapshot.claimable_points = int(extras["claimablePoints"])
                    if extras.get("streakDays", 0) > snapshot.streak_days:
                        snapshot.streak_days = int(extras["streakDays"])

                    bs_tile = act.get("bingSearch")
                    if bs_tile:
                        snapshot.search.streak_current = bs_tile["current"]
                        snapshot.search.streak_target = bs_tile["target"]
                        snapshot.search.streak_days = bs_tile.get("streak") or snapshot.search.streak_days

                    edge_tile = act.get("edgeBrowse")
                    if edge_tile:
                        snapshot.edge_browse = EdgeBrowseStatus(
                            available=True,
                            current_min=edge_tile["current"],
                            target_min=edge_tile["target"],
                            streak_days=edge_tile.get("streak") or 0,
                            completed=edge_tile["current"] >= edge_tile["target"],
                        )

                    web_country = snapshot.mobile_checkin.web_country or infer_web_country(
                        web_data=web_data,
                        cards=snapshot.daily_set_cards + snapshot.earn_daily_cards + snapshot.punch_cards,
                        search_max=snapshot.search.max_points,
                        page_lang=str(extras.get("pageLang") or ""),
                        has_chinese_ui=bool(extras.get("hasChineseUi")),
                    )
                    if web_country and not snapshot.mobile_checkin.web_country:
                        snapshot.mobile_checkin.web_country = web_country

                    mob_tile = act.get("mobileApp")
                    if mob_tile:
                        tile_cur = int(mob_tile["current"])
                        tile_tgt = int(mob_tile["target"]) or 1
                        tile_streak = int(mob_tile.get("streak") or mob_tile.get("days") or 0)
                        tile_incomplete = tile_tgt > 0 and tile_cur < tile_tgt
                        dapi_country = normalize_country_code(snapshot.mobile_checkin.dapi_country)
                        dapi_done = bool(snapshot.mobile_checkin.dapi_completed)
                        is_mismatch = countries_mismatch(web_country, dapi_country)

                        if not snapshot.mobile_checkin.available:
                            snapshot.mobile_checkin = MobileCheckInStatus(
                                available=True,
                                current=tile_cur,
                                target=tile_tgt,
                                streak_days=tile_streak or snapshot.mobile_checkin.streak_days,
                                completed=not tile_incomplete,
                                oauth_ready=snapshot.mobile_checkin.oauth_ready,
                                read_to_earn_current=snapshot.mobile_checkin.read_to_earn_current,
                                read_to_earn_max=snapshot.mobile_checkin.read_to_earn_max,
                                dapi_completed=dapi_done,
                                dapi_country=dapi_country,
                                web_country=web_country,
                                region_mismatch=bool(tile_incomplete and is_mismatch),
                            )
                        elif tile_incomplete and is_mismatch:
                            # Cross-region mismatch (e.g. web=cn 0/1 vs DAPI=us 1/1):
                            # DO NOT overwrite truthful incomplete web dashboard tile with DAPI success.
                            snapshot.mobile_checkin = MobileCheckInStatus(
                                available=True,
                                current=tile_cur,
                                target=tile_tgt,
                                streak_days=tile_streak or snapshot.mobile_checkin.streak_days,
                                completed=False,
                                oauth_ready=snapshot.mobile_checkin.oauth_ready,
                                read_to_earn_current=snapshot.mobile_checkin.read_to_earn_current,
                                read_to_earn_max=snapshot.mobile_checkin.read_to_earn_max,
                                dapi_completed=dapi_done,
                                dapi_country=dapi_country,
                                web_country=web_country,
                                region_mismatch=True,
                            )
                        else:
                            # Same region or unknown web market: preserve v2.2.0 DAPI lagging-tile protection.
                            merged_cur = max(tile_cur, snapshot.mobile_checkin.current)
                            merged_done = (not tile_incomplete) or snapshot.mobile_checkin.completed
                            snapshot.mobile_checkin = MobileCheckInStatus(
                                available=True,
                                current=merged_cur,
                                target=tile_tgt,
                                streak_days=tile_streak or snapshot.mobile_checkin.streak_days,
                                completed=merged_done,
                                oauth_ready=snapshot.mobile_checkin.oauth_ready,
                                read_to_earn_current=snapshot.mobile_checkin.read_to_earn_current,
                                read_to_earn_max=snapshot.mobile_checkin.read_to_earn_max,
                                dapi_completed=dapi_done,
                                dapi_country=dapi_country,
                                web_country=web_country,
                                region_mismatch=False,
                            )

                snapshot.missing_tasks = compute_missing_tasks(snapshot)
                snapshot.all_completed = len(snapshot.missing_tasks) == 0
                if save_cache and not (ev and ev.is_set()):
                    self._save_snapshot(snapshot)
                return snapshot

            # Fallback path: full bilingual DOM scraper across /dashboard and /earn
            dash = self._parse_dashboard(stop_event=ev)
            if ev and ev.is_set():
                return self._empty_stopped_snapshot()
            earn_bundle = self._parse_earn_page(include_search_breakdown=True, stop_event=ev)
            if ev and ev.is_set():
                return self._empty_stopped_snapshot()
        except Exception:
            if ev and ev.is_set():
                return self._empty_stopped_snapshot()
            raise

        earn = earn_bundle.get("earn") or {}
        bd = earn_bundle.get("breakdown")

        streak_tiles = earn.get("streakTiles") or {}
        act = dash.get("activities") or {}

        ds_cards = [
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
        ds_tile = act.get("dailySet") or streak_tiles.get("dailySet")
        ds_cur = ds_tile["current"] if ds_tile else sum(1 for c in ds_cards if c.completed)
        ds_tgt = ds_tile["target"] if ds_tile else (len(ds_cards) or 3)

        ed_cards = [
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
        ed_cur_pts = earn.get("earnDailyProgressCurrent", 0)
        ed_max_pts = earn.get("earnDailyProgressMax", 0)
        if ed_max_pts == 0 and ed_cards:
            ed_max_pts = sum(c.points for c in ed_cards)
            ed_cur_pts = sum(c.points for c in ed_cards if c.completed)

        p_cards = [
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

        bs_tile = act.get("bingSearch") or streak_tiles.get("bingSearch")
        if bd and bd.get("max", 0) > 0:
            search_status = SearchStatus(
                current=bd["current"],
                max_points=bd["max"],
                pts_per_search=3,
                streak_current=bs_tile["current"] if bs_tile else 0,
                streak_target=bs_tile["target"] if bs_tile else 1,
                streak_days=(bs_tile.get("days") or bs_tile.get("streak") or 0) if bs_tile else 0,
                source="points_breakdown",
            )
        else:
            search_status = SearchStatus(
                current=0,
                max_points=0,
                pts_per_search=3,
                streak_current=bs_tile["current"] if bs_tile else 0,
                streak_target=bs_tile["target"] if bs_tile else 1,
                streak_days=(bs_tile.get("days") or bs_tile.get("streak") or 0) if bs_tile else 0,
                source="fallback",
            )

        edge_tile = act.get("edgeBrowse") or streak_tiles.get("edgeBrowse")
        if edge_tile:
            edge_status = EdgeBrowseStatus(
                available=True,
                current_min=edge_tile["current"],
                target_min=edge_tile["target"],
                streak_days=edge_tile.get("days") or edge_tile.get("streak") or 0,
                completed=edge_tile["current"] >= edge_tile["target"],
            )
        else:
            edge_status = EdgeBrowseStatus(available=False, current_min=0, target_min=30, completed=False)

        mob_tile = act.get("mobileApp") or streak_tiles.get("mobileApp")
        acc_id = self.account.get("id", "default")
        oauth_ready = False
        try:
            prof_dir = resolve_profile_dir(self.account) if self.account else None
            oauth_ready = get_mobile_oauth_file(acc_id, prof_dir).exists()
        except Exception:
            pass

        # Merge authoritative DAPI /dapi/me check-in & Read-to-Earn status in DOM fallback too,
        # so lagging same-region web dashboard tiles (e.g. US region) do not falsely report 0/1,
        # while cross-region mismatches (e.g. web=cn 0/1 vs DAPI=us 1/1) remain truthfully 0/1.
        dapi_summary = None
        if oauth_ready and not (ev and ev.is_set()):
            dapi_summary = self._fetch_dapi_summary_best_effort(stop_event=ev)

        web_country = infer_web_country(
            cards=ds_cards + ed_cards + p_cards,
            search_max=search_status.max_points,
            page_lang=str(dash.get("pageLang") or ""),
            has_chinese_ui=bool(dash.get("hasChineseUi")),
            extra_texts=[bd.get("raw")] if isinstance(bd, dict) and bd.get("raw") else None,
        )
        dapi_country = normalize_country_code((dapi_summary or {}).get("country"))
        dapi_done = bool(isinstance(dapi_summary, dict) and dapi_summary.get("checkin_completed"))

        if mob_tile or (isinstance(dapi_summary, dict) and dapi_summary.get("checkin_available")):
            tile_cur = int(mob_tile["current"]) if mob_tile else 0
            tile_tgt = int(mob_tile["target"]) if mob_tile else int((dapi_summary or {}).get("checkin_target") or 1)
            tile_tgt = tile_tgt or 1
            tile_streak = int((mob_tile.get("days") or mob_tile.get("streak") or 0)) if mob_tile else 0
            dapi_cur = int((dapi_summary or {}).get("checkin_current") or (1 if dapi_done else 0))
            dapi_streak = int((dapi_summary or {}).get("checkin_streak") or 0)
            tile_incomplete = bool(mob_tile) and tile_tgt > 0 and tile_cur < tile_tgt
            is_mismatch = countries_mismatch(web_country, dapi_country)

            if tile_incomplete and is_mismatch:
                merged_cur = tile_cur
                merged_done = False
                region_mismatch = True
            else:
                merged_cur = max(tile_cur, dapi_cur)
                merged_done = (tile_tgt > 0 and merged_cur >= tile_tgt) or dapi_done
                region_mismatch = False

            mob_status = MobileCheckInStatus(
                available=True,
                current=merged_cur,
                target=tile_tgt,
                streak_days=tile_streak or dapi_streak,
                completed=merged_done,
                oauth_ready=oauth_ready or bool((dapi_summary or {}).get("oauth_ready")),
                read_to_earn_current=int((dapi_summary or {}).get("read_to_earn_current") or 0),
                read_to_earn_max=int((dapi_summary or {}).get("read_to_earn_max") or 0),
                dapi_completed=dapi_done,
                dapi_country=dapi_country,
                web_country=web_country,
                region_mismatch=region_mismatch,
            )
        else:
            mob_status = MobileCheckInStatus(
                available=False,
                oauth_ready=oauth_ready,
                read_to_earn_current=int((dapi_summary or {}).get("read_to_earn_current") or 0),
                read_to_earn_max=int((dapi_summary or {}).get("read_to_earn_max") or 0),
                dapi_completed=dapi_done,
                dapi_country=dapi_country,
                web_country=web_country,
                region_mismatch=False,
            )

        snapshot = DailySnapshot(
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            account_id=acc_id,
            account_email=self.account.get("email", ""),
            account_name=dash.get("accountName") or self.account.get("name", ""),
            total_points=dash.get("totalPoints", 0),
            streak_days=dash.get("streakDays", 0),
            claimable_points=dash.get("claimablePoints", 0),
            daily_set_current=ds_cur,
            daily_set_target=ds_tgt,
            daily_set_cards=ds_cards,
            earn_daily_cards=ed_cards,
            earn_daily_points_current=ed_cur_pts,
            earn_daily_points_max=ed_max_pts,
            punch_cards=p_cards,
            search=search_status,
            edge_browse=edge_status,
            mobile_checkin=mob_status,
        )
        snapshot.missing_tasks = compute_missing_tasks(snapshot)
        snapshot.all_completed = len(snapshot.missing_tasks) == 0

        if save_cache and not (ev and ev.is_set()):
            self._save_snapshot(snapshot)

        return snapshot
