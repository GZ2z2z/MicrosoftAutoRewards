# -*- coding: utf-8 -*-
"""Comprehensive regression tests for engine audit P0/P1/P2 fixes."""

from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from selenium.common.exceptions import StaleElementReferenceException

from app.models import CardTask, SearchStatus


class _FakeEl:
    def __init__(self, text="", tag="button", displayed=True, attrs=None, el_id="e1"):
        self._text = text
        self.tag_name = tag
        self._displayed = displayed
        self._attrs = dict(attrs or {})
        self.id = el_id
        self.stale = False

    @property
    def text(self):
        if self.stale:
            raise StaleElementReferenceException("stale element")
        return self._text

    def is_displayed(self):
        if self.stale:
            raise StaleElementReferenceException("stale element")
        return self._displayed

    def is_enabled(self):
        if self.stale:
            raise StaleElementReferenceException("stale element")
        return True

    def get_attribute(self, name):
        if self.stale:
            raise StaleElementReferenceException("stale element")
        return self._attrs.get(name)


class TestBrowserAuditFixes(unittest.TestCase):
    def test_cleanup_driver_process_bounds_hung_quit_and_supports_skip_quit(self):
        from app.engine import browser

        release_evt = threading.Event()

        def hung_quit():
            release_evt.wait(timeout=5.0)

        fake_proc = mock.MagicMock()
        fake_proc.is_running.return_value = True
        fake_proc.status.return_value = "running"

        fake_driver = mock.MagicMock()
        fake_driver.service.process.pid = 43210
        fake_driver.quit.side_effect = hung_quit

        try:
            with (
                mock.patch("psutil.Process", return_value=fake_proc),
                mock.patch("psutil.wait_procs", return_value=([fake_proc], [])),
            ):
                fake_proc.children.return_value = []
                t0 = time.monotonic()
                browser.cleanup_driver_process(fake_driver, quit_timeout=0.15, skip_quit=False)
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 1.5, "cleanup_driver_process must not block on hung driver.quit()")
                fake_proc.terminate.assert_called_once()

            # skip_quit=True must NOT call driver.quit() at all
            fake_driver2 = mock.MagicMock()
            fake_driver2.service.process.pid = 43211
            fake_proc2 = mock.MagicMock()
            fake_proc2.is_running.return_value = True
            fake_proc2.status.return_value = "running"
            fake_proc2.children.return_value = []
            with (
                mock.patch("psutil.Process", return_value=fake_proc2),
                mock.patch("psutil.wait_procs", return_value=([fake_proc2], [])),
            ):
                browser.cleanup_driver_process(fake_driver2, skip_quit=True)
            fake_driver2.quit.assert_not_called()
            fake_proc2.terminate.assert_called_once()
        finally:
            release_evt.set()

    def test_release_profile_locks_terminates_recursive_children(self):
        from app.engine import browser

        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "acc1"
            prof.mkdir()
            (prof / "lockfile").write_text("x", encoding="utf-8")

            child_proc = mock.MagicMock()
            child_proc.pid = 2002
            root_proc = mock.MagicMock()
            root_proc.pid = 2001
            root_proc.children.return_value = [child_proc]

            with (
                mock.patch.object(browser, "_matching_profile_procs", return_value=[root_proc]),
                mock.patch("psutil.wait_procs", return_value=([root_proc, child_proc], [])),
            ):
                browser.release_profile_locks(prof)

            root_proc.terminate.assert_called_once()
            child_proc.terminate.assert_called_once()
            self.assertFalse((prof / "lockfile").exists())

    def test_create_driver_respects_stop_event_and_stamps_mar_mode(self):
        from app.engine import browser

        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "acc_stop"
            stop_ev = threading.Event()
            stop_ev.set()
            with mock.patch.object(browser.webdriver, "Edge") as m_edge:
                with self.assertRaises(RuntimeError):
                    browser.create_driver(prof, mode="headless", engine="edge", stop_event=stop_ev)
                m_edge.assert_not_called()

            # Fallback releases profile locks and stamps _mar_mode
            fake_drv = mock.MagicMock()
            with (
                mock.patch.object(browser, "release_profile_locks") as m_rel,
                mock.patch.object(
                    browser.webdriver,
                    "Edge",
                    side_effect=[RuntimeError("window failed"), fake_drv],
                ),
                mock.patch.object(browser, "EdgeService", return_value=mock.MagicMock()),
            ):
                drv = browser.create_driver(prof, mode="background_window", engine="edge")
            self.assertIs(drv, fake_drv)
            self.assertEqual(drv._mar_mode, "headless")
            self.assertGreaterEqual(m_rel.call_count, 2, "Must release profile locks before retrying fallback")


class TestEdgeBrowseAndInspectorFixes(unittest.TestCase):
    def test_is_driver_headless_detects_mar_mode_and_ua(self):
        from app.engine import edge_browse

        drv = mock.MagicMock()
        drv.capabilities = {"browserName": "MicrosoftEdge"}  # W3C msedgedriver omits ms:edgeOptions
        drv._mar_mode = "headless"
        self.assertTrue(edge_browse._is_driver_headless(drv))

        drv._mar_mode = "background_window"
        self.assertFalse(edge_browse._is_driver_headless(drv))

        drv2 = mock.MagicMock(spec=["capabilities", "execute_script"])
        drv2.capabilities = {}
        drv2.execute_script.return_value = "Mozilla/5.0 ... HeadlessEdg/134.0"
        self.assertTrue(edge_browse._is_driver_headless(drv2))

    def test_check_edge_progress_forces_reload_on_dom_fallback(self):
        from app.engine import edge_browse

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://rewards.bing.com/dashboard"
        fake_inspector = mock.MagicMock()
        fake_inspector.get_edge_browse_tile.return_value = {"current": 12, "target": 30}
        stop_ev = threading.Event()

        with mock.patch("app.engine.rewards_api.fetch_getuserinfo_in_browser", return_value=None) as m_api:
            res = edge_browse._check_edge_progress(fake_driver, fake_inspector, "b_tab", "c_tab", stop_event=stop_ev)

        self.assertEqual(res, {"current": 12, "target": 30})
        m_api.assert_called_once_with(fake_driver, stop_event=stop_ev)
        fake_inspector.get_edge_browse_tile.assert_called_once_with(stop_event=stop_ev, force_reload=True)

    def test_edge_browse_aborts_early_when_stalled_in_headless_mode(self):
        from app.engine import edge_browse

        fake_driver = mock.MagicMock()
        fake_driver._mar_mode = "headless"
        fake_driver.current_window_handle = "b_tab"
        fake_driver.window_handles = ["b_tab", "c_tab"]
        fake_driver.current_url = "https://www.msn.cn/zh-cn"
        fake_inspector = mock.MagicMock()

        # Simulate clock advancing 6 minutes per loop iteration so progress check fires each time
        fake_now = {"t": 1000.0}

        def advance_time():
            fake_now["t"] += 370.0
            return fake_now["t"]

        check_calls = {"n": 0}

        def stalled_check(*a, **kw):
            check_calls["n"] += 1
            return {"current": 0, "target": 30}

        with (
            mock.patch.object(edge_browse, "human_sleep", return_value=False),
            mock.patch.object(edge_browse, "interruptible_sleep", return_value=False),
            mock.patch.object(edge_browse, "simulate_scroll"),
            mock.patch.object(edge_browse, "wait_for_document_ready", return_value=True),
            mock.patch.object(edge_browse, "_check_edge_progress", side_effect=stalled_check),
            mock.patch.object(edge_browse.time, "time", side_effect=advance_time),
        ):
            res = edge_browse.run_edge_30min_browsing(
                fake_driver,
                fake_inspector,
                initial_tile={"current": 0, "target": 30},
            )

        self.assertFalse(res["completed"])
        self.assertTrue(res.get("stalled"))
        self.assertEqual(check_calls["n"], 2, "Headless stall cutoff must abort after 2 stalled checks, not 45 min")

    def test_inspector_fetch_full_snapshot_navigates_to_dashboard_from_earn(self):
        from app.engine import inspector as insp_mod

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://rewards.bing.com/earn"

        def fake_get(url):
            fake_driver.current_url = url

        fake_driver.get.side_effect = fake_get
        insp = insp_mod.RewardsInspector(fake_driver, {"id": "acc1", "name": "U", "email": "u@e.com"})

        web_payload = {
            "dashboard": {
                "userStatus": {
                    "availablePoints": 500,
                    "counters": {"pcSearch": [{"pointProgress": 60, "pointProgressMax": 60}]},
                },
                "dailySetPromotions": {},
                "morePromotions": [],
            }
        }
        extras = {
            "claimablePoints": 15,
            "streakDays": 4,
            "activities": {"edgeBrowse": {"current": 10, "target": 30, "streak": 2}},
        }

        with (
            mock.patch.object(insp_mod, "wait_for_document_ready", return_value=True),
            mock.patch.object(insp_mod, "_sleep_interruptible", return_value=False),
            mock.patch.object(insp_mod, "save_web_cookies_from_driver", return_value=1),
            mock.patch.object(insp_mod, "fetch_getuserinfo_in_browser", return_value=web_payload),
            mock.patch.object(insp, "_fetch_dapi_summary_best_effort", return_value=None),
            mock.patch.object(insp, "_read_dashboard_web_extras", return_value=extras) as m_extras,
        ):
            snap = insp.fetch_full_snapshot(save_cache=False)

        fake_driver.get.assert_called_once_with(insp_mod.DASHBOARD_URL)
        m_extras.assert_called_once()
        self.assertTrue(snap.edge_browse.available)
        self.assertEqual(snap.edge_browse.current_min, 10)
        self.assertEqual(snap.claimable_points, 15)
        self.assertFalse(snap.all_completed)

    def test_inspector_daily_set_excludes_redeem_before_section_interactive(self):
        src = (Path(__file__).resolve().parent.parent / "app" / "engine" / "inspector.py").read_text(encoding="utf-8")
        idx_start = src.index("// First pass: capture classic a[href] cards")
        idx_end = src.index("// Second pass:", idx_start)
        first_pass = src[idx_start:idx_end]
        self.assertIn("if (href.includes('/redeem'))", first_pass)
        self.assertLess(
            first_pass.index("if (href.includes('/redeem'))"),
            first_pass.index("sectionInteractive.push(el)"),
        )


class TestSolversAuditFixes(unittest.TestCase):
    def test_solve_quiz_completes_multi_question_classic_input_quiz(self):
        from app.engine import solvers

        # Classic Bing quiz: <input id="rqAnswerOption0..3" value="..."> with empty .text,
        # auto-advancing across 3 questions WITHOUT any Next button!
        questions = [
            ("1/3", ["Alpha", "Beta", "Gamma", "Delta"]),
            ("2/3", ["Red", "Blue", "Green", "Yellow"]),
            ("3/3", ["Cat", "Dog", "Bird", "Fish"]),
        ]
        state = {"q": 0}

        def make_opts(q_idx):
            _, vals = questions[q_idx]
            return [
                _FakeEl(text="", tag="input", attrs={"id": f"rqAnswerOption{i}", "value": v}, el_id=f"q{q_idx}_o{i}")
                for i, v in enumerate(vals)
            ]

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://www.bing.com/search?q=quiz"

        def fake_find_elements(by, sel):
            if sel == ".btq_quesP":
                return []
            if "rqAnswerOption" in sel and "Next" not in sel:
                if state["q"] < len(questions):
                    return make_opts(state["q"])
            return []

        def fake_exec(script, *args):
            if "__quiz_done__" in script:
                return "__quiz_done__" if state["q"] >= len(questions) else ""
            if "#rqHeaderCredits" in script:
                return questions[state["q"]][0] if state["q"] < len(questions) else ""
            return None

        clicked_values = []

        def fake_click(driver, el, **kwargs):
            val = el.get_attribute("value")
            clicked_values.append((state["q"], el.get_attribute("id"), val))
            # Even if the exact same slot rqAnswerOption0 is correct on every question, quiz advances!
            state["q"] += 1
            return True

        fake_driver.find_elements.side_effect = fake_find_elements
        fake_driver.execute_script.side_effect = fake_exec

        with (
            mock.patch.object(solvers, "native_click", side_effect=fake_click),
            mock.patch.object(solvers, "human_sleep", return_value=False),
            mock.patch.object(solvers, "_wake_bing_rewards_badge"),
            # Always pick first option (rqAnswerOption0) to verify tried_sigs does NOT block slot 0 on Q2/Q3!
            mock.patch.object(solvers.random, "choice", side_effect=lambda seq: seq[0]),
        ):
            ok = solvers.solve_quiz(fake_driver)

        self.assertTrue(ok)
        self.assertEqual(state["q"], 3, "Must complete all 3 auto-advancing classic quiz questions")
        self.assertEqual([v[2] for v in clicked_values], ["Alpha", "Red", "Cat"])

    def test_solve_poll_skips_this_or_that_and_this_or_that_loops_all_questions(self):
        from app.engine import solvers

        state = {"q": 0}
        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://www.bing.com/search?q=this+or+that"

        def fake_exec(script, *args):
            if "data-serpquery" in script:
                return True  # multi-question This-or-That indicator
            if "#quizCompleteContainer" in script:
                return state["q"] >= 5
            return None

        def fake_find_elements(by, sel):
            if "btOptionCard" in sel and state["q"] < 5:
                stale_card = _FakeEl(text="Stale", tag="div", el_id="stale")
                stale_card.stale = True
                return [
                    stale_card,
                    _FakeEl(text=f"OptA_{state['q']}", tag="div", el_id="btoption0"),
                    _FakeEl(text=f"OptB_{state['q']}", tag="div", el_id="btoption1"),
                ]
            return []

        def fake_click(driver, el, **kwargs):
            state["q"] += 1
            return True

        fake_driver.execute_script.side_effect = fake_exec
        fake_driver.find_elements.side_effect = fake_find_elements

        with (
            mock.patch.object(solvers, "native_click", side_effect=fake_click),
            mock.patch.object(solvers, "human_sleep", return_value=False),
            mock.patch.object(solvers, "_wake_bing_rewards_badge"),
        ):
            self.assertFalse(solvers.solve_poll(fake_driver), "solve_poll must NOT hijack This-or-That quizzes")
            self.assertTrue(solvers.solve_this_or_that(fake_driver))
        self.assertEqual(state["q"], 5, "solve_this_or_that must loop across all questions, not stop after Q1")


class TestClaimerAuditFixes(unittest.TestCase):
    def test_claimer_handles_stale_element_reloads_on_none_and_excludes_en_trigger(self):
        from app.engine import claimer

        en_trigger = _FakeEl(text="Claim 30", tag="button", el_id="trig_en")
        btn1 = _FakeEl(text="Claim points", tag="button", el_id="c1")
        btn2_stale = _FakeEl(text="Claim points", tag="button", el_id="c2")
        btn2_fresh = _FakeEl(text="Claim points", tag="button", el_id="c2_new")

        state = {"open": False, "clicks": 0}
        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://rewards.bing.com/dashboard"

        def fake_find(by, sel):
            if "role='dialog'" in sel and "Drawer" in sel:
                return []  # force global fallback to verify English trigger exclusion!
            if sel == "button, [role='button'], a":
                return [en_trigger]
            if sel == "button, [role='button']":
                if not state["open"]:
                    return [en_trigger]
                if state["clicks"] == 0:
                    return [en_trigger, btn1, btn2_stale]
                if state["clicks"] == 1:
                    return [en_trigger, btn2_fresh]
                return [en_trigger]
            return []

        def fake_click(driver, el, **kwargs):
            if el is en_trigger:
                state["open"] = True
                return True
            if el is btn1:
                state["clicks"] += 1
                # Clicking btn1 causes drawer re-render making btn2_stale stale!
                btn2_stale.stale = True
                return True
            if el is btn2_fresh:
                state["clicks"] += 1
                return True
            return False

        fake_driver.find_elements.side_effect = fake_find
        fake_driver.execute_script.return_value = 1

        fake_inspector = mock.MagicMock()
        fake_inspector._parse_dashboard.side_effect = [
            {"claimablePoints": 30, "totalPoints": 1000},
            {"claimablePoints": 0, "totalPoints": 1030},
        ]

        with (
            mock.patch.object(claimer, "native_click", side_effect=fake_click) as m_click,
            mock.patch.object(claimer, "human_sleep", return_value=False),
            mock.patch.object(claimer, "wait_for_document_ready", return_value=True),
        ):
            # pre_claimable=None while already on /dashboard MUST still reload DASHBOARD_URL!
            res = claimer.claim_available_points(fake_driver, fake_inspector, pre_claimable=None)

        self.assertEqual(res["claimed"], 30)
        self.assertEqual(res["clicked"], 2)
        self.assertGreaterEqual(fake_driver.get.call_count, 2, "Must reload /dashboard on entry when pre_claimable is None")
        clicked_els = [c.args[1] for c in m_click.call_args_list]
        self.assertEqual(clicked_els.count(en_trigger), 1, "English trigger badge must NOT be re-clicked in global fallback")


class TestDailyTasksAuditFixes(unittest.TestCase):
    def test_click_card_closes_extra_tabs_on_exception_and_run_daily_set_isolates_errors(self):
        from app.engine import daily_tasks

        fake_driver = mock.MagicMock()
        fake_driver.current_window_handle = "main_tab"
        fake_driver.window_handles = ["main_tab"]
        fake_driver.current_url = "https://rewards.bing.com/dashboard"
        fake_driver.find_elements.return_value = []

        def fake_exec(script, *args):
            if "window.open" in script:
                fake_driver.window_handles = ["main_tab", "extra_tab"]
            return None

        closed_tabs = []

        def fake_close():
            cur = fake_driver.switch_to.window.call_args.args[0]
            closed_tabs.append(cur)
            if cur in fake_driver.window_handles:
                fake_driver.window_handles.remove(cur)

        fake_driver.execute_script.side_effect = fake_exec
        fake_driver.close.side_effect = fake_close

        card1 = CardTask(title="Broken Card", points=10, url="https://example.com/slow")
        card2 = CardTask(title="Good Card", points=10, url="https://example.com/ok")

        with (
            mock.patch.object(daily_tasks, "human_sleep", return_value=False),
            mock.patch.object(daily_tasks, "solve_page_activities", side_effect=TimeoutError("page timeout")),
        ):
            with self.assertRaises(TimeoutError):
                daily_tasks._click_card_and_execute(fake_driver, card1, daily_tasks.DASHBOARD_URL)

        self.assertIn("extra_tab", closed_tabs, "finally: must close leaked extra tab on exception")
        self.assertEqual(fake_driver.switch_to.window.call_args.args[0], "main_tab")

        # Now verify run_daily_set isolates Card #1 failure and still executes Card #2
        executed_titles = []

        def fake_card_exec(drv, card, *a, **kw):
            executed_titles.append(card.title)
            if card.title == "Broken Card":
                raise TimeoutError("card 1 timed out")
            return True

        fake_inspector = mock.MagicMock()
        fake_inspector._parse_dashboard.return_value = {
            "dailySetCards": [
                {"title": "Broken Card", "completed": False},
                {"title": "Good Card", "completed": True},
            ]
        }

        with (
            mock.patch.object(daily_tasks, "_click_card_and_execute", side_effect=fake_card_exec),
            mock.patch.object(daily_tasks, "_verify_card_completed_via_api", return_value=True),
            mock.patch.object(daily_tasks, "_get_getuserinfo_in_browser", return_value=None),
            mock.patch.object(daily_tasks, "wait_for_document_ready", return_value=True),
            mock.patch.object(daily_tasks, "human_sleep", return_value=False),
        ):
            res = daily_tasks.run_daily_set(fake_driver, fake_inspector, pre_cards=[card1, card2])

        self.assertEqual(executed_titles, ["Broken Card", "Good Card"])
        self.assertEqual(res["verified_done"], 1)
        # Final DOM fallback must request force_reload=True
        fake_inspector._parse_dashboard.assert_called_with(stop_event=None, force_reload=True)


class TestSearcherAndKeywordsAuditFixes(unittest.TestCase):
    def test_searcher_check_progress_avoids_duplicate_api_call_and_keeps_search_tab(self):
        from app.engine.searcher import BingSearcher

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://www.bing.com/search?q=test"
        fake_driver.current_window_handle = "search_tab"
        fake_driver.window_handles = ["search_tab", "rewards_tab"]

        def fake_switch(handle):
            fake_driver.current_window_handle = handle
            if handle == "rewards_tab":
                fake_driver.current_url = "https://rewards.bing.com/dashboard"
            else:
                fake_driver.current_url = "https://www.bing.com/search?q=test"

        fake_driver.switch_to.window.side_effect = fake_switch

        fake_inspector = mock.MagicMock()
        fake_inspector.get_search_status_via_api.return_value = None
        dom_tab_seen = []

        def fake_dom_only(stop_event=None):
            dom_tab_seen.append(fake_driver.current_window_handle)
            return SearchStatus(current=30, max_points=90, pts_per_search=3, source="points_breakdown")

        fake_inspector.get_search_status_only.side_effect = fake_dom_only

        bs = BingSearcher(fake_driver, fake_inspector)
        tab_state = {"rewards_tab": "rewards_tab", "search_tab": "search_tab"}
        with mock.patch("app.engine.rewards_api.fetch_getuserinfo_in_browser") as m_direct_api:
            st = bs._check_progress(tab_state)

        self.assertEqual(st.current, 30)
        m_direct_api.assert_not_called()
        self.assertEqual(dom_tab_seen, ["rewards_tab"], "DOM fallback must run on rewards_tab, not hijack search_tab")
        self.assertEqual(fake_driver.current_window_handle, "search_tab")

    def test_searcher_waits_for_navigation_after_enter_and_clicks_submit_if_unchanged(self):
        from app.engine import searcher as searcher_mod
        from app.engine.searcher import BingSearcher

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://www.bing.com/search?q=old"
        fake_driver.execute_script.return_value = "complete"

        box = mock.MagicMock()
        box.is_displayed.return_value = True
        box.is_enabled.return_value = True
        box.get_attribute.return_value = ""

        submit_btn = _FakeEl(text="", tag="input", el_id="sb_form_go")

        def fake_find(by, sel):
            if "sb_form_q" in sel:
                return [box]
            if "sb_form_go" in sel:
                return [submit_btn]
            return []

        def fake_click(drv, el, **kwargs):
            if el is submit_btn:
                fake_driver.current_url = "https://www.bing.com/search?q=new"
            return True

        fake_driver.find_elements.side_effect = fake_find
        bs = BingSearcher(fake_driver, mock.MagicMock())

        with (
            mock.patch.object(searcher_mod, "native_click", side_effect=fake_click) as m_click,
            mock.patch.object(searcher_mod, "human_sleep", return_value=False),
            mock.patch.object(searcher_mod, "interruptible_sleep", return_value=False),
            mock.patch.object(searcher_mod, "wait_for_document_ready", return_value=True),
            mock.patch.object(searcher_mod.random, "random", return_value=0.99),
            mock.patch.object(searcher_mod.time, "monotonic", side_effect=[0.0, 0.1, 2.5, 3.0, 3.1]),
        ):
            ok = bs._type_and_submit_query("new")

        self.assertTrue(ok)
        clicked_els = [c.args[1] for c in m_click.call_args_list]
        self.assertIn(submit_btn, clicked_els, "Must click #sb_form_go when Enter did not change URL")
        self.assertEqual(fake_driver.current_url, "https://www.bing.com/search?q=new")

    def test_keywords_no_urllib_double_retry_and_caches_empty_trending(self):
        from data import keywords

        keywords._TRENDING_CACHE.clear()
        fake_sess = mock.MagicMock()
        fake_sess.get.side_effect = TimeoutError("network unreachable")

        with (
            mock.patch("app.engine.rewards_api.create_http_session", return_value=fake_sess),
            mock.patch("urllib.request.urlopen", side_effect=AssertionError("Must NOT retry timeout via urllib")),
        ):
            r1 = keywords.fetch_trending_keywords(locale="zh-cn", timeout=0.5)
            calls_after_first = fake_sess.get.call_count
            r2 = keywords.fetch_trending_keywords(locale="zh-cn", timeout=0.5)

        self.assertEqual(r1, [])
        self.assertEqual(r2, [])
        self.assertGreaterEqual(calls_after_first, 1)
        self.assertEqual(
            fake_sess.get.call_count,
            calls_after_first,
            "Empty failure must be cached for today so subsequent search batches do not stall",
        )

        # stop_event immediately short-circuits without network calls
        keywords._TRENDING_CACHE.clear()
        stop_ev = threading.Event()
        stop_ev.set()
        fake_sess.get.reset_mock()
        with mock.patch("app.engine.rewards_api.create_http_session", return_value=fake_sess):
            r3 = keywords.fetch_trending_keywords(locale="zh-cn", stop_event=stop_ev)
        self.assertEqual(r3, [])
        fake_sess.get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
