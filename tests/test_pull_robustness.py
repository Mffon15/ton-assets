"""اختبارات متانة السحب: استجابات API مشوّهة وملفات yaml/json تالفة لا تُسقط السحب."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

import dexes
import generator
import parser
from utlis import normalize_address

ROOT = Path(__file__).resolve().parent.parent


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class AddressTests(unittest.TestCase):
    def test_workchain_with_underscore_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "workchain"):
            normalize_address("1_0:" + "11" * 32, to_raw=True)

    def test_workchain_with_plus_or_spaces_is_rejected(self):
        for bad in ("+0:" + "11" * 32, "0 :" + "11" * 32):
            with self.assertRaises(ValueError, msg=bad):
                normalize_address(bad, to_raw=True)


class ParserPullTests(unittest.TestCase):
    def test_missing_assets_dir_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            result = parser.get_assets_from_dirs(Path(td) / "nope", set(), session=object())
        self.assertEqual(result, {"blacklist": [], "whitelist": []})

    def test_malformed_json_file_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            cat = Path(td) / "cat"
            cat.mkdir()
            (cat / "bad.json").write_text("{not json", encoding="utf-8")
            (cat / "good.json").write_text(
                json.dumps({
                    "metadata": {"label": "x", "category": "c", "website": "", "description": ""},
                    "addresses": [],
                }),
                encoding="utf-8",
            )
            result = parser.get_assets_from_dirs(Path(td), set(), session=object())
        self.assertEqual(result, {"blacklist": [], "whitelist": []})

    def test_direct_json_files_in_assets_dir_are_collected(self):
        raw = "0:" + "55" * 32
        friendly = normalize_address(raw, to_raw=False)
        with tempfile.TemporaryDirectory() as td:
            assets_dir = Path(td) / "assets"
            assets_dir.mkdir()
            (assets_dir / "direct.json").write_text(
                json.dumps({
                    "metadata": {"label": "x", "category": "c", "website": "", "description": ""},
                    "addresses": [{"address": raw}],
                }),
                encoding="utf-8",
            )
            with patch("parser.get_types_from_tonapi", return_value=["wallet"]):
                result = parser.get_assets_from_dirs(assets_dir, set(), session=object())
        self.assertEqual([a.address for a in result["whitelist"]], [friendly])

    def test_unclassified_addresses_trigger_manual_review_warning(self):
        # فشل TonAPI (أو حساب بلا واجهات) يُصنَّف whitelist وكان صامتاً — الآن يُحذَّر بوضوح.
        raw = "0:" + "66" * 32
        friendly = normalize_address(raw, to_raw=False)
        with tempfile.TemporaryDirectory() as td:
            assets_dir = Path(td) / "assets"
            cat = assets_dir / "cat"
            cat.mkdir(parents=True)
            (cat / "x.json").write_text(
                json.dumps({
                    "metadata": {"label": "x", "category": "c", "website": "", "description": ""},
                    "addresses": [{"address": raw}],
                }),
                encoding="utf-8",
            )
            with self.assertLogs(level="WARNING") as logs:
                with patch("parser.get_types_from_tonapi", return_value=[]):
                    result = parser.get_assets_from_dirs(assets_dir, set(), session=object())
        self.assertEqual([a.address for a in result["whitelist"]], [friendly])
        self.assertTrue(any("مراجعة يدوية" in line for line in logs.output))

    def test_clone_failure_raises_clear_runtime_error(self):
        with tempfile.TemporaryDirectory() as td:
            with patch("parser.TON_LABELS_REPO", "https://github.com/nonexistent/repo-xyz.git"):
                with self.assertRaisesRegex(RuntimeError, "git clone"):
                    parser.clone_ton_labels_repo(Path(td) / "dest")


class DexesPullTests(unittest.TestCase):
    def test_stonfi_none_asset_list_returns_empty(self):
        with patch("dexes.requests.get", return_value=FakeResponse({"asset_list": None})):
            self.assertEqual(getattr(dexes, "__get_stonfi_assets")(), [])

    def test_stonfi_non_dict_payload_returns_empty(self):
        with patch("dexes.requests.get", return_value=FakeResponse(["not", "a", "dict"])):
            self.assertEqual(getattr(dexes, "__get_stonfi_assets")(), [])

    def test_dedust_dict_payload_returns_empty(self):
        with patch("dexes.requests.get", return_value=FakeResponse({"unexpected": "dict"})):
            self.assertEqual(getattr(dexes, "__get_dedust_assets")(), [])

    def test_dedust_non_dict_items_are_skipped(self):
        with patch("dexes.requests.get", return_value=FakeResponse(["x", 1, None])):
            self.assertEqual(getattr(dexes, "__get_dedust_assets")(), [])

    def test_backed_missing_deployment_address_is_skipped(self):
        payload = {"nodes": [{"name": "X", "symbol": "X", "deployments": [{"network": "ton"}]}]}
        with patch("dexes.requests.get", return_value=FakeResponse(payload)):
            self.assertEqual(getattr(dexes, "__get_backed_assets")(), [])

    def test_backed_none_nodes_returns_empty(self):
        with patch("dexes.requests.get", return_value=FakeResponse({"nodes": None})):
            self.assertEqual(getattr(dexes, "__get_backed_assets")(), [])

    def test_routers_none_list_keeps_existing_file(self):
        with tempfile.TemporaryDirectory() as td:
            old_cwd = os.getcwd()
            os.chdir(td)
            try:
                Path("accounts").mkdir()
                Path("accounts/ston.yaml").write_text("[]\n", encoding="utf-8")
                with patch("dexes.requests.get", return_value=FakeResponse({"router_list": None})):
                    dexes.update_stonfi_routers()
                self.assertEqual(Path("accounts/ston.yaml").read_text(encoding="utf-8"), "[]\n")
            finally:
                os.chdir(old_cwd)


class GeneratorPullTests(unittest.TestCase):
    def _run_in_tmp(self, fn):
        old_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as td:
            os.chdir(td)
            try:
                return fn(td)
            finally:
                os.chdir(old_cwd)

    def test_empty_jetton_yaml_is_skipped(self):
        def run(_td):
            Path("jettons").mkdir()
            Path("jettons/empty.yaml").write_text("", encoding="utf-8")
            Path("jettons/good.yaml").write_text(
                yaml.safe_dump([{"name": "A", "symbol": "A", "address": "0:" + "11" * 32}]),
                encoding="utf-8",
            )
            result = generator.merge_jettons()
            self.assertEqual(len(result), 1)
            data = json.loads(Path("jettons.json").read_text(encoding="utf-8"))
            self.assertEqual(len(data), 1)
            # لا بقايا ملفات مؤقتة من الكتابة الذرّية
            leftovers = [p for p in Path(".").iterdir() if p.name.startswith(".tmp-")]
            self.assertEqual(leftovers, [])
        self._run_in_tmp(run)

    def test_non_string_image_fails_with_clear_message(self):
        def run(_td):
            Path("jettons").mkdir()
            Path("jettons/bad.yaml").write_text(
                yaml.safe_dump([{"name": "A", "symbol": "A", "address": "0:" + "11" * 32, "image": 123}]),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(Exception, "invalid field type for image"):
                generator.merge_jettons()
        self._run_in_tmp(run)

    def test_invalid_jetton_address_fails_with_context(self):
        def run(_td):
            Path("jettons").mkdir()
            Path("jettons/bad.yaml").write_text(
                yaml.safe_dump([{"name": "A", "symbol": "A", "address": "not-an-address"}]),
                encoding="utf-8",
            )
            with self.assertRaisesRegex(Exception, "invalid address for A"):
                generator.merge_jettons()
        self._run_in_tmp(run)

    def test_missing_accounts_files_are_tolerated(self):
        def run(_td):
            Path("accounts").mkdir()
            Path("accounts/infrastructure.yaml").write_text("[]", encoding="utf-8")
            result = generator.merge_accounts([])
            self.assertEqual(result, [])
            self.assertTrue(Path("accounts.json").exists())
        self._run_in_tmp(run)

    def test_single_mapping_accounts_file_is_collected(self):
        def run(_td):
            Path("accounts").mkdir()
            Path("accounts/infrastructure.yaml").write_text(
                yaml.safe_dump({"name": "Solo", "address": "0:" + "22" * 32}),
                encoding="utf-8",
            )
            result = generator.merge_accounts([])
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0][0], "Solo")
        self._run_in_tmp(run)

    def test_new_accounts_file_from_pull_is_collected(self):
        def run(_td):
            Path("accounts").mkdir()
            for name in ("infrastructure", "defi", "celebrities", "givers", "custodians",
                         "bridges", "validators", "scammers", "notcoin", "dapps", "ston"):
                Path(f"accounts/{name}.yaml").write_text("[]", encoding="utf-8")
            Path("accounts/new_upstream.yaml").write_text(
                yaml.safe_dump([{"name": "New", "address": "0:" + "33" * 32}]),
                encoding="utf-8",
            )
            accounts = []
            generator.merge_accounts(accounts)
            self.assertEqual(len(accounts), 1)
            self.assertEqual(accounts[0]["name"], "New")
        self._run_in_tmp(run)


class ValidatePullTests(unittest.TestCase):
    def test_entry_without_address_does_not_crash_validator(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "accounts.json").write_text(json.dumps([{"name": "x"}]), encoding="utf-8")
            (root / "jettons.json").write_text("[]", encoding="utf-8")
            (root / "collections.json").write_text("[]", encoding="utf-8")
            for sub in ("accounts", "jettons", "collections"):
                (root / sub).mkdir()
            proc = subprocess.run(
                [sys.executable, str(ROOT / "validate_assets.py")],
                cwd=root, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("عنوان غير صالح", proc.stdout)
            self.assertNotIn("Traceback", proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
