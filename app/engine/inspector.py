# -*- coding: utf-8 -*-
"""
Real-time Microsoft Rewards status inspector.
Reads actual live DOM & drawer state from https://rewards.bing.com/dashboard and /earn
with zero hardcoded point caps (dynamically detects 0/15, 0/60, 0/90, etc.).
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from app.config import get_mobile_oauth_file, get_snapshot_file, resolve_profile_dir
from app.engine.browser import simulate_scroll, wait_for_document_ready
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


class RewardsInspector:
    def __init__(self, driver, account: Optional[Dict[str, Any]] = None):
        self.driver = driver
        self.account = account or {}

    def is_logged_in(self, navigate: bool = True) -> bool:
        if navigate:
            self.driver.get(DASHBOARD_URL)
            wait_for_document_ready(self.driver, 15)
            time.sleep(3.0)
        cur = (self.driver.current_url or "").lower()
        if "login.live.com" in cur or "signin" in cur or "login.microsoftonline.com" in cur:
            return False
        return "rewards.bing.com" in cur

    def wait_for_interactive_login(self, timeout_sec: int = 240) -> bool:
        self.driver.get(DASHBOARD_URL)
        end = time.time() + timeout_sec
        while time.time() < end:
            cur = (self.driver.current_url or "").lower()
            if "rewards.bing.com" in cur and "login." not in cur and "signin" not in cur:
                time.sleep(3.0)
                return True
            time.sleep(2.0)
        return False

    def _parse_dashboard(self) -> Dict[str, Any]:
        if "rewards.bing.com/dashboard" not in (self.driver.current_url or "").lower():
            self.driver.get(DASHBOARD_URL)
            wait_for_document_ready(self.driver, 15)
            time.sleep(3.2)
        else:
            time.sleep(1.0)

        # Ensure BOTH "每日活动 (Daily Set)" and "活动 (Activities)" sections are expanded if collapsed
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
            if toggled:
                time.sleep(1.1)
        except Exception:
            pass

        simulate_scroll(self.driver, steps=2)

        raw = self.driver.execute_script(
            r"""
            const result = {
                accountName: '',
                totalPoints: 0,
                streakDays: 0,
                claimablePoints: 0,
                dailySetCards: [],
                activities: {
                    bingSearch: null,
                    dailySet: null,
                    edgeBrowse: null,
                    mobileApp: null
                }
            };

            const bodyText = document.body.innerText || '';

            // 1. Account name from profile button or header
            const btns = Array.from(document.querySelectorAll('button, a, div[role="button"]'));
            for (const b of btns) {
                const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                if ((t.includes('会员') || t.includes('Member') || t.includes('Level')) && t.length < 120) {
                    const lines = (b.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
                    if (lines.length > 0 && !lines[0].includes('会员')) {
                        result.accountName = lines[0];
                        break;
                    }
                }
            }

            // 2. Total available points
            const availLink = btns.find(b => {
                const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                return (t.startsWith('可用积分') || t.startsWith('Available points')) && t.length < 60;
            });
            if (availLink) {
                const m = (availLink.innerText || '').match(/([\d,]+)/);
                if (m) result.totalPoints = parseInt(m[1].replace(/,/g, ''), 10) || 0;
            }
            if (!result.totalPoints) {
                const m = bodyText.match(/(?:可用积分|Available\s*points)[^\d]*([\d,]+)/i);
                if (m) result.totalPoints = parseInt(m[1].replace(/,/g, ''), 10) || 0;
            }

            // 3. Claimable points
            const claimBtn = btns.find(b => {
                const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                return (t.includes('可领取') || t.toLowerCase().includes('claim')) && /\d+/.test(t) && t.length < 40 && b.children.length <= 5;
            });
            if (claimBtn) {
                const m = (claimBtn.innerText || '').match(/(\d+)/);
                if (m) result.claimablePoints = parseInt(m[1], 10) || 0;
            }

            // 4. Streak days
            const streakBtn = btns.find(b => {
                const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                return (t.includes('每日连续打卡') || t.toLowerCase().includes('daily streak')) && /\d+/.test(t) && t.length < 45;
            });
            if (streakBtn) {
                const m = (streakBtn.innerText || '').match(/(\d+)/);
                if (m) result.streakDays = parseInt(m[1], 10) || 0;
            }
            if (!result.streakDays) {
                const sm = bodyText.match(/(?:每日连续打卡|连续打卡)[^\d]*(\d+)\s*天/);
                if (sm) result.streakDays = parseInt(sm[1], 10) || 0;
            }

            // 5. Activity tiles under "活动" section
            const tileEls = Array.from(document.querySelectorAll('button, div[role="button"], a'));
            for (const b of tileEls) {
                const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                if (!t || t.length > 80) continue;

                // 必应 搜索: 1/1 4
                let m = t.match(/^必应\s*搜索[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/);
                if (m && !result.activities.bingSearch) {
                    result.activities.bingSearch = {
                        current: parseInt(m[1], 10),
                        target: parseInt(m[2], 10),
                        streak: m[3] ? parseInt(m[3], 10) : 0
                    };
                    continue;
                }
                // 每日活动 活动: 3/3 4
                m = t.match(/^每日活动\s*活动[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/);
                if (m && !result.activities.dailySet) {
                    result.activities.dailySet = {
                        current: parseInt(m[1], 10),
                        target: parseInt(m[2], 10),
                        streak: m[3] ? parseInt(m[3], 10) : 0
                    };
                    continue;
                }
                // Microsoft Edge 分钟: 30/30 1
                m = t.match(/^Microsoft Edge\s*(?:分钟|min(?:utes)?)[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/i);
                if (m && !result.activities.edgeBrowse) {
                    result.activities.edgeBrowse = {
                        current: parseInt(m[1], 10),
                        target: parseInt(m[2], 10),
                        streak: m[3] ? parseInt(m[3], 10) : 0
                    };
                    continue;
                }
                // 移动应用 签到: 1/1 5
                m = t.match(/^移动应用\s*(?:签到|check-?in)[:：]?\s*(\d+)\s*\/\s*(\d+)(?:\s+(\d+))?/i);
                if (m && !result.activities.mobileApp) {
                    result.activities.mobileApp = {
                        current: parseInt(m[1], 10),
                        target: parseInt(m[2], 10),
                        streak: m[3] ? parseInt(m[3], 10) : 0
                    };
                    continue;
                }
            }

            // 6. Daily Set section cards strictly scoped under H2 "每日活动"
            const h2s = Array.from(document.querySelectorAll('h2'));
            const dailyH2 = h2s.find(h => {
                const ht = (h.innerText || h.textContent || '').trim();
                const low = ht.toLowerCase();
                return ht.startsWith('每日活动') || low.startsWith('daily set');
            });
            if (dailyH2) {
                const allEls = Array.from(document.querySelectorAll('h2, a[href]'));
                let inDaily = false;
                const seen = new Set();
                for (const el of allEls) {
                    if (el.tagName === 'H2') {
                        if (el === dailyH2) { inDaily = true; continue; }
                        if (inDaily) break;
                        continue;
                    }
                    if (!inDaily) continue;
                    const href = el.getAttribute('href') || '';
                    if (!href || href.includes('/redeem') || href.includes('/refer')) continue;

                    const rawText = (el.innerText || el.textContent || el.getAttribute('aria-label') || '').trim();
                    const lines = rawText.split('\n').map(s => s.trim()).filter(Boolean);
                    let url = href;
                    if (url.startsWith('/')) url = 'https://rewards.bing.com' + url;

                    let title = lines.length > 0 ? lines[0] : '';
                    if (!title) {
                        try {
                            const u = new URL(url, location.origin);
                            const q = u.searchParams.get('q');
                            if (q) title = q.trim();
                        } catch (e) {}
                    }
                    if (!title) title = '每日活动';
                    if (seen.has(title) && seen.has(url)) continue;
                    seen.add(title);
                    seen.add(url);

                    const fullText = rawText.replace(/\s+/g, ' ').trim();
                    let pts = 0;
                    const pm = fullText.match(/\+\s*(\d+)/) || fullText.match(/\b(\d+)\s*(?:已完成|Completed)?\s*$/i);
                    if (pm) pts = parseInt(pm[1], 10);
                    if (!pts && /dailyset|rewards/i.test(url)) pts = 10;

                    const hasCheck = el.innerHTML.includes('CheckMark') ||
                                     el.innerHTML.includes('viewBox="0 0 7 6"') ||
                                     /(?:^|\s)已完成(?:\s|$)/i.test(fullText) ||
                                     /(?:^|\s)Completed(?:\s|$)/i.test(fullText);
                    const locked = /未解锁|locked|仅限/i.test(fullText);

                    result.dailySetCards.push({
                        title,
                        points: pts,
                        completed: hasCheck,
                        locked,
                        url
                    });
                    if (result.dailySetCards.length >= 3) break;
                }
            }

            return result;
            """
        )
        return raw or {}

    def _parse_earn_page(self, include_search_breakdown: bool = True) -> Dict[str, Any]:
        if "rewards.bing.com/earn" not in (self.driver.current_url or "").lower():
            self.driver.get(EARN_URL)
            wait_for_document_ready(self.driver, 15)
            time.sleep(3.5)
        else:
            time.sleep(1.0)

        # Ensure "日常任务" section is expanded if it has a collapse toggle
        self.driver.execute_script(
            r"""
            const h2s = Array.from(document.querySelectorAll('h2'));
            const earnH2 = h2s.find(h => (h.innerText || '').trim() === '日常任务');
            if (earnH2) {
                const headerBar = earnH2.closest('div');
                const toggleBtn = headerBar ? headerBar.querySelector('button[aria-expanded="false"]') : null;
                if (toggleBtn) toggleBtn.click();
            }
            """
        )
        time.sleep(0.8)
        simulate_scroll(self.driver, steps=3)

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

            // 1. Parse "连续打卡任务" tiles on /earn as backup/supplement
            const btns = Array.from(document.querySelectorAll('button'));
            for (const b of btns) {
                const t = (b.innerText || '').replace(/\s+/g, ' ').trim();
                if (t.length > 160) continue;
                if (t.includes('必应搜索连续打卡')) {
                    const m = t.match(/搜索[:：]\s*(\d+)\s*\/\s*(\d+)/);
                    const d = t.match(/第\s*(\d+)\s*天/);
                    if (m) out.streakTiles.bingSearch = { current: +m[1], target: +m[2], days: d ? +d[1] : 0 };
                } else if (t.includes('每日连续打卡活动')) {
                    const m = t.match(/活动[:：]\s*(\d+)\s*\/\s*(\d+)/);
                    const d = t.match(/第\s*(\d+)\s*天/);
                    if (m) out.streakTiles.dailySet = { current: +m[1], target: +m[2], days: d ? +d[1] : 0 };
                } else if (t.includes('Edge 浏览连续打卡')) {
                    const m = t.match(/分钟[:：]\s*(\d+)\s*\/\s*(\d+)/);
                    const d = t.match(/第\s*(\d+)\s*天/);
                    if (m) out.streakTiles.edgeBrowse = { current: +m[1], target: +m[2], days: d ? +d[1] : 0 };
                } else if (t.includes('必应应用连续打卡')) {
                    const m = t.match(/签到[:：]\s*(\d+)\s*\/\s*(\d+)/);
                    const d = t.match(/第\s*(\d+)\s*天/);
                    if (m) out.streakTiles.mobileApp = { current: +m[1], target: +m[2], days: d ? +d[1] : 0 };
                }
            }

            // 2. Walk H2 sections on /earn: "任务" (punch cards) and "日常任务" (earn daily)
            const nodes = Array.from(document.querySelectorAll('h2, a[href], div'));
            const h2s = Array.from(document.querySelectorAll('h2'));
            const questH2 = h2s.find(h => (h.innerText || '').trim() === '任务');
            const dailyH2 = h2s.find(h => (h.innerText || '').trim() === '日常任务');

            // Read "日常任务 45/45" header ratio
            if (dailyH2) {
                let p = dailyH2.parentElement;
                for (let i = 0; i < 3 && p; i++) {
                    const m = (p.innerText || '').match(/日常任务\s*(\d+)\s*\/\s*(\d+)/);
                    if (m) {
                        out.earnDailyProgressCurrent = parseInt(m[1], 10);
                        out.earnDailyProgressMax = parseInt(m[2], 10);
                        break;
                    }
                    p = p.parentElement;
                }
            }

            // Collect links in DOM order by section
            const stream = Array.from(document.querySelectorAll('h2, a[href]'));
            let section = '';
            const seenDaily = new Set();
            const seenPunch = new Set();

            for (const el of stream) {
                if (el.tagName === 'H2') {
                    const txt = (el.innerText || '').trim();
                    if (txt === '任务') section = 'quest';
                    else if (txt === '日常任务') section = 'earn_daily';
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

                // Exclude redeem / refer / store / rnoreward=1 promo cards
                if (href.includes('/redeem') || href.includes('/refer') || href.includes('rnoreward=1') || href.includes('microsoftstore.com')) {
                    continue;
                }

                if (section === 'quest') {
                    // Punch card / quest
                    const title = lines.find(l => !/^到期日期/.test(l) && !/^\+?\d+$/.test(l) && !/个任务$/.test(l)) || lines[0];
                    if (!title || seenPunch.has(title)) continue;
                    seenPunch.add(title);

                    const progMatch = fullText.match(/(\d+)\s*\/\s*(\d+)\s*个?任务/);
                    const ptsMatch = fullText.match(/\+\s*([\d,]+)/);
                    const locked = /桌面奖励应用|rewards\s*app\s*only|app\s*only|仅限.*应用|未解锁/i.test(fullText + ' ' + href);
                    const completed = progMatch ? (parseInt(progMatch[1], 10) >= parseInt(progMatch[2], 10)) : /已完成/.test(fullText);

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

                    // Must carry a point value badge (either "+15", "15 已完成", or trailing coin number "15")
                    // Ignore pure promo cards without any point number
                    let points = 0;
                    const lastLine = lines[lines.length - 1];
                    const prevLine = lines.length >= 2 ? lines[lines.length - 2] : '';

                    if (/^\+\s*(\d+)$/.test(lastLine)) {
                        points = parseInt(lastLine.replace('+', '').trim(), 10);
                    } else if (/^(\d+)$/.test(lastLine)) {
                        points = parseInt(lastLine, 10);
                    } else if ((lastLine === '已完成' || lastLine === 'Completed') && /^\+?\d+$/.test(prevLine)) {
                        points = parseInt(prevLine.replace('+', '').trim(), 10);
                    } else {
                        const pm = fullText.match(/\+\s*(\d+)\s*$/) || fullText.match(/\b(\d{1,3})\s*已完成$/);
                        if (pm) points = parseInt(pm[1], 10);
                    }

                    if (!points || points <= 0 || points >= 300) continue;
                    seenDaily.add(title);

                    const hasCheck = el.innerHTML.includes('CheckMark') ||
                                     el.innerHTML.includes('viewBox="0 0 7 6"') ||
                                     /(?:^|\s)已完成(?:\s|$)/i.test(fullText) ||
                                     /(?:^|\s)Completed(?:\s|$)/i.test(fullText);
                    const locked = /未解锁|locked|仅限/i.test(fullText);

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
        if include_search_breakdown:
            search_breakdown = self._read_points_breakdown_drawer()

        return {"earn": earn_data or {}, "breakdown": search_breakdown}

    def _read_points_breakdown_drawer(self) -> Optional[Dict[str, Any]]:
        """
        Click '积分明细' on /earn and read the REAL Bing search counter (e.g. 0/15 or 33/60).
        """
        for attempt in range(2):
            try:
                clicked = self.driver.execute_script(
                    r"""
                    const els = Array.from(document.querySelectorAll('a, button, div[role="button"], span, p'));
                    for (const el of els) {
                        const t = (el.innerText || '').trim();
                        if (t === '积分明细' || t === 'Points breakdown' || t.startsWith('积分明细')) {
                            el.click();
                            return true;
                        }
                    }
                    return false;
                    """
                )
                if not clicked:
                    time.sleep(1.5)
                    continue

                # Wait for dialog containing "必应搜索"
                WebDriverWait(self.driver, 8).until(
                    lambda d: d.execute_script(
                        "return Array.from(document.querySelectorAll('[role=\"dialog\"], [class*=\"Drawer\" i], [class*=\"drawer\" i]')).some(x => (x.innerText || '').includes('必应搜索') || (x.innerText || '').includes('Bing search'));"
                    )
                )
                time.sleep(0.6)

                parsed = self.driver.execute_script(
                    r"""
                    const dialogs = Array.from(document.querySelectorAll('[role="dialog"], [class*="Drawer" i], [class*="drawer" i]'));
                    for (const dlg of dialogs) {
                        const txt = (dlg.innerText || '');
                        if (!txt.includes('必应搜索') && !txt.includes('Bing search')) continue;
                        const m = txt.match(/(?:必应搜索|Bing\s*search)\s*[\r\n\s]*(\d+)\s*\/\s*(\d+)/i);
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

                # Close drawer cleanly
                self.driver.execute_script(
                    r"""
                    const closeBtns = Array.from(document.querySelectorAll('[role="dialog"] button, button[aria-label="关闭"], button[aria-label="Close"]'));
                    for (const b of closeBtns) {
                        const t = (b.innerText || '').trim();
                        const aria = (b.getAttribute('aria-label') || '').trim();
                        if (t === '关闭' || t === '✕' || t === '×' || aria === '关闭' || aria === 'Close' || t === '') {
                            b.click();
                            break;
                        }
                    }
                    """
                )
                time.sleep(0.5)

                if parsed and parsed.get("max", 0) > 0:
                    return parsed
            except Exception:
                time.sleep(1.0)
        return None

    def get_edge_browse_tile(self) -> Optional[Dict[str, Any]]:
        """Read Edge 30-min browsing tile from /dashboard, falling back to /earn streakTiles."""
        dash = self._parse_dashboard()
        tile = (dash.get("activities") or {}).get("edgeBrowse")
        if tile:
            return tile
        earn_bundle = self._parse_earn_page(include_search_breakdown=False)
        earn = earn_bundle.get("earn") or {}
        return (earn.get("streakTiles") or {}).get("edgeBrowse")

    def get_mobile_app_tile(self) -> Optional[Dict[str, Any]]:
        """Read Mobile App check-in tile from /dashboard, falling back to /earn streakTiles."""
        dash = self._parse_dashboard()
        tile = (dash.get("activities") or {}).get("mobileApp")
        if tile:
            return tile
        earn_bundle = self._parse_earn_page(include_search_breakdown=False)
        earn = earn_bundle.get("earn") or {}
        return (earn.get("streakTiles") or {}).get("mobileApp")

    def get_search_status_only(self) -> SearchStatus:
        """Fast helper for BingSearcher to check real live search points."""
        if "rewards.bing.com/earn" not in (self.driver.current_url or "").lower():
            self.driver.get(EARN_URL)
            wait_for_document_ready(self.driver, 15)
            time.sleep(3.0)
        bd = self._read_points_breakdown_drawer()
        if bd and bd.get("max", 0) > 0:
            return SearchStatus(
                current=bd["current"],
                max_points=bd["max"],
                pts_per_search=3,
                source="points_breakdown",
            )
        return SearchStatus(current=0, max_points=0, pts_per_search=3, source="unknown")

    def fetch_full_snapshot(self, save_cache: bool = True) -> DailySnapshot:
        dash = self._parse_dashboard()
        earn_bundle = self._parse_earn_page(include_search_breakdown=True)
        earn = earn_bundle.get("earn") or {}
        bd = earn_bundle.get("breakdown")

        streak_tiles = earn.get("streakTiles") or {}
        act = dash.get("activities") or {}

        # Daily set cards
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

        # Earn daily cards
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

        # Punch cards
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

        # Search status (REAL cap from 积分明细 drawer!)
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

        # Edge 30 min browse status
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

        # Mobile check-in status
        mob_tile = act.get("mobileApp") or streak_tiles.get("mobileApp")
        acc_id = self.account.get("id", "default")
        oauth_ready = False
        try:
            prof_dir = resolve_profile_dir(self.account) if self.account else None
            oauth_ready = get_mobile_oauth_file(acc_id, prof_dir).exists()
        except Exception:
            pass

        if mob_tile:
            mob_status = MobileCheckInStatus(
                available=True,
                current=mob_tile["current"],
                target=mob_tile["target"],
                streak_days=mob_tile.get("days") or mob_tile.get("streak") or 0,
                completed=mob_tile["current"] >= mob_tile["target"],
                oauth_ready=oauth_ready,
            )
        else:
            mob_status = MobileCheckInStatus(available=False, oauth_ready=oauth_ready)

        # Evaluate overall completion honestly
        missing: List[str] = []
        if ds_cur < ds_tgt or any(not c.completed and not c.locked for c in ds_cards):
            missing.append(f"每日活动 ({ds_cur}/{ds_tgt})")
        pending_ed = [c for c in ed_cards if not c.completed and not c.locked]
        if pending_ed or (not ed_cards and ed_max_pts > 0 and ed_cur_pts < ed_max_pts):
            missing.append(f"日常任务 ({ed_cur_pts}/{ed_max_pts})")
        if mob_status.available and not mob_status.completed:
            missing.append(f"移动应用签到 ({mob_status.current}/{mob_status.target})")
        if edge_status.available and not edge_status.completed:
            missing.append(f"Edge 浏览 ({edge_status.current_min}/{edge_status.target_min} 分钟)")
        if search_status.max_points > 0 and search_status.current < search_status.max_points:
            missing.append(f"必应搜索 ({search_status.current}/{search_status.max_points} 分)")
        elif search_status.source != "points_breakdown":
            missing.append("必应搜索 (积分明细未读取)")
        claimable = dash.get("claimablePoints", 0)
        if claimable > 0:
            missing.append(f"待领取积分 ({claimable} 分)")

        snapshot = DailySnapshot(
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            account_id=acc_id,
            account_email=self.account.get("email", ""),
            account_name=dash.get("accountName") or self.account.get("name", ""),
            total_points=dash.get("totalPoints", 0),
            streak_days=dash.get("streakDays", 0),
            claimable_points=claimable,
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
            all_completed=len(missing) == 0,
            missing_tasks=missing,
        )

        if save_cache and acc_id:
            try:
                get_snapshot_file(acc_id).write_text(
                    json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception as e:
                logger.warn(f"保存状态快照失败: {e}", "inspector")

        return snapshot
