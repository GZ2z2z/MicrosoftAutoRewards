# -*- coding: utf-8 -*-
"""Tests for app/config.py, app/models.py, app/logger.py, and DPAPI helpers."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import app.config as cfg_mod
from app.models import CardTask
from tests._helpers import isolated_config_env


class TestConfigSafetyAndDefaults(unittest.TestCase):
    def test_atomic_write_json_creates_and_replaces_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "nested" / "sample.json"
            cfg_mod.atomic_write_json(target, {"a": 1, "b": "中文"})
            self.assertTrue(target.exists())
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 1, "b": "中文"})

            cfg_mod.atomic_write_json(target, {"a": 2})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a": 2})
            # No stray temp files left behind
            remaining = [p.name for p in target.parent.iterdir()]
            self.assertEqual(remaining, ["sample.json"])

    def test_load_config_never_overwrites_corrupt_json(self):
        with isolated_config_env() as root:
            corrupt_content = "{not valid json!! truncated"
            cfg_mod.CONFIG_FILE.write_text(corrupt_content, encoding="utf-8")

            # load_config may either raise or return safe defaults,
            # but MUST NEVER clobber the corrupt file on disk!
            try:
                cfg = cfg_mod.load_config()
                self.assertIsInstance(cfg, dict)
            except Exception:
                pass

            self.assertEqual(
                cfg_mod.CONFIG_FILE.read_text(encoding="utf-8"),
                corrupt_content,
                "Corrupt app_config.json was overwritten by load_config()!",
            )

    def test_mutate_config_thread_safety(self):
        with isolated_config_env():
            cfg_mod.load_config()
            errors: list[Exception] = []
            num_threads = 12

            def worker(idx: int):
                try:
                    def _mut(c: dict):
                        c.setdefault("test_items", {})[f"k{idx}"] = idx
                        return c
                    cfg_mod.mutate_config(_mut)
                except Exception as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            final_cfg = cfg_mod.load_config()
            items = final_cfg.get("test_items", {})
            for i in range(num_threads):
                self.assertEqual(items.get(f"k{i}"), i, f"Lost update for k{i}")

    def test_get_account_by_id_strict_lookup(self):
        cfg = {
            "active_account_id": "acc1",
            "accounts": [
                {"id": "acc1", "name": "One"},
                {"id": "acc2", "name": "Two"},
            ],
        }
        self.assertEqual(cfg_mod.get_account_by_id(cfg, "acc2")["id"], "acc2")
        self.assertIsNone(cfg_mod.get_account_by_id(cfg, "nonexistent"))
        self.assertEqual(
            cfg_mod.get_account_by_id(cfg, "nonexistent", fallback_first=True)["id"],
            "acc1",
        )
        # account_id=None falls back to active_account_id
        self.assertEqual(cfg_mod.get_account_by_id(cfg, None)["id"], "acc1")

    def test_legacy_main_not_resurrected_after_deletion(self):
        with isolated_config_env() as root:
            legacy_dir = root / "edge_profile"
            legacy_dir.mkdir(parents=True, exist_ok=True)
            (legacy_dir / "Local State").write_text("{}", encoding="utf-8")

            cfg1 = cfg_mod.load_config()
            ids1 = [a["id"] for a in cfg1["accounts"]]
            self.assertIn("legacy_main", ids1)

            # Delete legacy_main and add another account
            def _remove_legacy(c: dict):
                c["accounts"] = [
                    {
                        "id": "acc_cn",
                        "name": "CN",
                        "email": "cn@example.com",
                        "profile_dir": "profiles/acc_cn",
                        "enabled": True,
                    }
                ]
                c["active_account_id"] = "acc_cn"
                return c

            cfg_mod.mutate_config(_remove_legacy)
            cfg2 = cfg_mod.load_config()
            ids2 = [a["id"] for a in cfg2["accounts"]]
            self.assertNotIn(
                "legacy_main",
                ids2,
                "legacy_main was resurrected after being removed!",
            )

    def test_path_helpers_and_strict_account_id_validation(self):
        with isolated_config_env() as root:
            acc = {"id": "user_01", "profile_dir": "profiles/user_01"}
            cookies_path = cfg_mod.get_web_cookies_file(acc)
            device_path = cfg_mod.get_mobile_device_file(acc)
            sentinel_path = cfg_mod.get_login_sentinel_file(acc)
            kw_path = cfg_mod.get_used_keywords_file("user_01")

            self.assertEqual(cookies_path.name, "web_cookies.bin")
            self.assertEqual(device_path.name, "mobile_device.json")
            self.assertEqual(sentinel_path.name, ".login_session.json")
            self.assertEqual(kw_path.name, "used_keywords_user_01.json")

            for bad_id in ("../evil", "a/b", "a\\b", "has space", "", "x;rm"):
                with self.assertRaises(ValueError, msg=f"Should reject unsafe id: {bad_id!r}"):
                    cfg_mod.get_used_keywords_file(bad_id)
                with self.assertRaises(ValueError, msg=f"Should reject unsafe id: {bad_id!r}"):
                    cfg_mod.get_status_file(bad_id)

    def test_anti_risk_control_defaults(self):
        dc = cfg_mod.DEFAULT_CONFIG
        self.assertGreaterEqual(dc["browser"]["min_search_delay"], 20)
        self.assertGreaterEqual(dc["browser"]["max_search_delay"], 45)
        self.assertEqual(dc["browser"].get("edge_browse_mode"), "background_window")
        self.assertTrue(
            dc.get("api_first_inspect")
            or dc["browser"].get("api_first_inspect")
            or dc["tasks"].get("api_first_inspect"),
            "api_first_inspect default must be True",
        )
        sched = dc["schedule"]
        self.assertEqual(sched.get("random_jitter_min"), 30)
        self.assertEqual(sched.get("account_gap_min"), 8)
        self.assertEqual(sched.get("account_gap_max"), 20)

    def test_card_task_backwards_compatible_fields(self):
        c1 = CardTask(title="Quiz")
        self.assertEqual(c1.offer_id, "")
        self.assertEqual(c1.hash, "")
        self.assertEqual(c1.promotion_type, "")
        c2 = CardTask(title="Poll", offer_id="OF123", hash="abc", promotion_type="urlreward")
        d = c2.to_dict()
        self.assertEqual(d["offer_id"], "OF123")
        self.assertEqual(d["hash"], "abc")
        self.assertEqual(d["promotion_type"], "urlreward")


class TestDpapiAndEncryptedJson(unittest.TestCase):
    def test_dpapi_protect_unprotect_roundtrip(self):
        from app.engine import rewards_api

        secret = b'{"access_token": "tok_123", "refresh_token": "ref_456"}'
        blob = rewards_api.dpapi_protect(secret)
        self.assertIsInstance(blob, bytes)
        if sys.platform == "win32":
            self.assertNotEqual(blob, secret, "DPAPI output on Windows must be encrypted, not plaintext")
        recovered = rewards_api.dpapi_unprotect(blob)
        self.assertEqual(recovered, secret)

    def test_encrypted_json_and_plaintext_migration(self):
        from app.engine import rewards_api

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "mobile_oauth.json"
            payload = {"access_token": "abc", "refresh_token": "xyz", "expires_at": 9999999999}

            # 1) Write legacy plaintext JSON directly
            p.write_text(json.dumps(payload), encoding="utf-8")

            # 2) read_encrypted_json must read legacy plaintext seamlessly and migrate it
            loaded = rewards_api.read_encrypted_json(p)
            self.assertEqual(loaded, payload)

            # Verify migrated file is no longer raw plaintext on Windows
            if sys.platform == "win32":
                raw_after = p.read_bytes()
                self.assertNotIn(
                    b'"refresh_token": "xyz"',
                    raw_after,
                    "Legacy plaintext OAuth file should be migrated to DPAPI-encrypted storage",
                )
                # Re-reading encrypted file returns exact same payload
                loaded2 = rewards_api.read_encrypted_json(p)
                self.assertEqual(loaded2, payload)

            # 3) Explicit write_encrypted_json roundtrip
            p2 = Path(td) / "fresh.bin"
            rewards_api.write_encrypted_json(p2, {"cookies": [{"name": "MUID", "value": "123"}]})
            self.assertEqual(
                rewards_api.read_encrypted_json(p2),
                {"cookies": [{"name": "MUID", "value": "123"}]},
            )


if __name__ == "__main__":
    unittest.main()
