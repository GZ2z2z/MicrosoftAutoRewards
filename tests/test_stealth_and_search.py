# -*- coding: utf-8 -*-
"""Offline/mocked tests for browser.py, keywords.py, searcher.py, claimer.py, daily_tasks.py."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from app.models import CardTask, DailySnapshot, SearchStatus


class TestBrowserProcessAndStealth(unittest.TestCase):
    def test_exact_user_data_dir_matching_no_substring_collision(self):
        from app.engine import browser

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            foo_dir = root / "profiles" / "foo"
            foo2_dir = root / "profiles" / "foo_2"
            foo_dir.mkdir(parents=True)
            foo2_dir.mkdir(parents=True)

            class FakeProc:
                def __init__(self, pid: int, name: str, cmdline: list[str]):
                    self.pid = pid
                    self.info = {"pid": pid, "name": name, "cmdline": cmdline}

            procs = [
                FakeProc(101, "msedge.exe", ["msedge.exe", f"--user-data-dir={foo_dir}"]),
                FakeProc(102, "msedge.exe", ["msedge.exe", f"--user-data-dir={foo2_dir}"]),
                FakeProc(103, "msedge.exe", ["msedge.exe", "--user-data-dir", str(foo_dir)]),
                FakeProc(104, "msedge.exe", ["msedge.exe", f'--user-data-dir="{foo2_dir}"']),
                FakeProc(105, "notepad.exe", ["notepad.exe", str(foo_dir)]),
            ]

            with mock.patch("psutil.process_iter", return_value=procs):
                matched = list(browser._matching_profile_procs(foo_dir))

            matched_pids = {p.pid for p in matched}
            self.assertIn(101, matched_pids)
            self.assertIn(103, matched_pids)
            self.assertNotIn(102, matched_pids, "profiles\\foo must NOT match profiles\\foo_2!")
            self.assertNotIn(104, matched_pids, "profiles\\foo must NOT match quoted profiles\\foo_2!")
            self.assertNotIn(105, matched_pids, "Non-browser process must NOT match")

    def test_browser_options_and_geometry_stealth(self):
        from app.engine import browser

        with tempfile.TemporaryDirectory() as td:
            prof = Path(td) / "profiles" / "acc_cn"
            prof.mkdir(parents=True)

            # Geometry must be realistic on-screen and deterministic per profile
            geom1 = browser.get_profile_window_geometry(prof)
            geom2 = browser.get_profile_window_geometry(prof)
            self.assertEqual(geom1, geom2)
            # Support tuple (w, h, x, y) or dict
            if isinstance(geom1, dict):
                w, h, x, y = geom1["width"], geom1["height"], geom1["x"], geom1["y"]
            else:
                w, h, x, y = geom1
            self.assertGreaterEqual(w, 1200)
            self.assertGreaterEqual(h, 700)
            self.assertGreaterEqual(x, 0, "Window X must be on-screen, not off-screen (-2400)")
            self.assertGreaterEqual(y, 0, "Window Y must be on-screen, not off-screen (-2400)")

            opts = browser.build_browser_options(prof, mode="background_window", is_chrome=False)
            args = list(getattr(opts, "arguments", []))
            arg_str = " ".join(args)
            self.assertIn("--disable-blink-features=AutomationControlled", arg_str)
            for forbidden in (
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-popup-blocking",
                "--disable-extensions",
                "--disable-component-extensions-with-background-pages",
                "--disable-gpu",
                "-2400",
            ):
                self.assertNotIn(forbidden, arg_str, f"Forbidden flag in background_window options: {forbidden}")

            # Chrome fallback must NOT spoof stale Edg/133 UA
            chrome_opts = browser.build_browser_options(prof, mode="background_window", is_chrome=True)
            chrome_args = " ".join(getattr(chrome_opts, "arguments", []))
            self.assertNotIn("Edg/", chrome_args)


class TestKeywordsDedupAndPool(unittest.TestCase):
    def test_keywords_30_day_dedup_and_pool_size(self):
        from data import keywords

        self.assertGreaterEqual(len(keywords.SEARCH_KEYWORDS_ZH), 200, "ZH keyword pool should have 200+ items")
        self.assertGreaterEqual(len(keywords.SEARCH_KEYWORDS_EN), 100, "EN keyword pool should have 100+ items")

        with tempfile.TemporaryDirectory() as td:
            used_file = Path(td) / "used_keywords_test.json"
            batch1 = keywords.get_search_keywords(
                "acc1", 40, locale="zh-cn", used_file=used_file, fetch_trending=False
            )
            batch2 = keywords.get_search_keywords(
                "acc1", 40, locale="zh-cn", used_file=used_file, fetch_trending=False
            )

            self.assertEqual(len(batch1), 40)
            self.assertEqual(len(batch2), 40)
            self.assertEqual(len(set(batch1)), 40, "Batch 1 should not have duplicates")
            self.assertEqual(len(set(batch2)), 40, "Batch 2 should not have duplicates")
            overlap = set(batch1) & set(batch2)
            self.assertEqual(
                overlap,
                set(),
                f"30-day dedup failed: repeated keywords across runs: {list(overlap)[:5]}",
            )
            self.assertTrue(used_file.exists(), "Used keywords history file should be persisted")


class TestSearcherBehavior(unittest.TestCase):
    def test_searcher_uses_search_box_and_stops_on_first_zero_gain(self):
        from app.engine.searcher import BingSearcher

        fake_driver = mock.MagicMock()
        fake_driver.current_url = "https://www.bing.com/"
        fake_driver.window_handles = ["h1"]
        fake_driver.current_window_handle = "h1"
        fake_driver.execute_script.return_value = "complete"

        search_input = mock.MagicMock()
        search_input.is_displayed.return_value = True
        search_input.is_enabled.return_value = True
        search_input.get_attribute.return_value = ""

        def fake_find_elements(by, val):
            if "sb_form_q" in str(val):
                return [search_input]
            return []

        fake_driver.find_element.return_value = search_input
        fake_driver.find_elements.side_effect = fake_find_elements

        fake_inspector = mock.MagicMock()
        # Return unchanged progress (30/90) -> FIRST zero-gain batch must trigger immediate cooldown stop!
        zero_gain_status = SearchStatus(current=30, max_points=90, pts_per_search=3, source="api_getuserinfo")
        fake_inspector.get_search_status_via_api.return_value = zero_gain_status
        fake_inspector.get_search_status_only.return_value = zero_gain_status

        stop_ev = threading.Event()
        with (
            mock.patch("time.sleep", return_value=None),
            mock.patch("random.random", return_value=0.99),  # skip random SERP click / autosuggest click
            mock.patch(
                "app.engine.searcher.get_search_keywords",
                side_effect=lambda account_id, count, **kw: [f"测试关键词{i}" for i in range(count)],
            ),
            mock.patch("app.engine.searcher.human_sleep", return_value=None),
            mock.patch("app.engine.searcher.simulate_scroll", return_value=None),
            mock.patch("app.engine.searcher.native_click", return_value=True),
        ):
            bs = BingSearcher(fake_driver, fake_inspector)
            res = bs.perform_searches(
                min_delay=0.01,
                max_delay=0.02,
                stop_event=stop_ev,
                pre_search_status=zero_gain_status,
                account_id="test_acc",
            )

        # Verify search box was interacted with (send_keys called)
        self.assertTrue(
            search_input.send_keys.called,
            "Searcher must type into #sb_form_q search box instead of direct URL navigation",
        )
        # Verify NO direct driver.get('https://www.bing.com/search?q=...') calls
        for call in fake_driver.get.call_args_list:
            url = str(call.args[0]) if call.args else ""
            self.assertNotIn(
                "/search?q=",
                url,
                f"Searcher must NOT navigate directly to search URL: {url}",
            )
        # Verify stopped on FIRST zero-gain mini-batch (3 or 4 searches only!)
        self.assertIn(res["searches_run"], (3, 4), f"Expected 1 mini-batch of 3-4 searches, got {res['searches_run']}")
        self.assertTrue(res["cooldown"], "cooldown should be True after first zero-gain batch")


class TestClaimerAndDailyTasks(unittest.TestCase):
    def test_claimer_skips_reload_when_pre_claimable_zero(self):
        from app.engine import claimer

        fake_driver = mock.MagicMock()
        fake_inspector = mock.MagicMock()
        res = claimer.claim_available_points(fake_driver, fake_inspector, pre_claimable=0)
        fake_driver.get.assert_not_called()
        if isinstance(res, dict):
            self.assertEqual(res.get("claimed", 0), 0)

    def test_daily_set_skips_when_pre_snap_already_completed(self):
        from app.engine import daily_tasks

        fake_driver = mock.MagicMock()
        fake_inspector = mock.MagicMock()
        done_snap = DailySnapshot(
            daily_set_current=3,
            daily_set_target=3,
            daily_set_cards=[
                CardTask(title="D1", points=10, completed=True),
                CardTask(title="D2", points=30, completed=True),
                CardTask(title="D3", points=10, completed=True),
            ],
        )
        daily_tasks.run_daily_set(fake_driver, fake_inspector, pre_snap=done_snap)
        # Should not scrape dashboard again when pre_snap already shows all daily set cards completed
        fake_inspector.get_daily_set_only.assert_not_called()


if __name__ == "__main__":
    unittest.main()
