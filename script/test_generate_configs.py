"""Tests for generate-configs.py (no network: API responses are mocked).

Run from the repo root:  python3 -m unittest discover -s script
"""
import importlib.util
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_spec = importlib.util.spec_from_file_location(
    "generate_configs", Path(__file__).with_name("generate-configs.py"))
gc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gc)


def symbols(loader, payload):
    with mock.patch.object(gc, "load_json_from_url", return_value=payload):
        return loader("http://unused")


class StatusFilterTest(unittest.TestCase):
    def test_bingx_requires_status_1(self):
        payload = {"data": {"symbols": [
            {"symbol": "BTC-USDT", "status": 1, "apiStateBuy": True, "apiStateSell": True},
            # delisted pairs stay listed: status 0, apiState* still true
            {"symbol": "XMR-USDT", "status": 0, "apiStateBuy": True, "apiStateSell": True},
            {"symbol": "FOO-USDT", "status": 25, "apiStateBuy": True, "apiStateSell": True},
            {"symbol": "BAR-USDT", "status": 1, "apiStateBuy": False, "apiStateSell": True},
        ]}}
        self.assertEqual(symbols(gc.get_bingx_symbols, payload), ["btcusdt"])

    def test_bitget_requires_online(self):
        payload = {"data": [
            {"symbol": "BTCUSDT", "status": "online"},
            {"symbol": "HOTUSDT", "status": "offline"},
            {"symbol": "RUNEUSDT", "status": "halt"},
        ]}
        self.assertEqual(symbols(gc.get_bitget_symbols, payload), ["btcusdt"])

    def test_okx_requires_live_spot(self):
        payload = {"data": [
            {"instType": "SPOT", "state": "live", "baseCcy": "BTC", "quoteCcy": "USDT"},
            {"instType": "SPOT", "state": "suspend", "baseCcy": "JST", "quoteCcy": "USDT"},
            {"instType": "SPOT", "state": "preopen", "baseCcy": "NEW", "quoteCcy": "USDT"},
            {"instType": "SWAP", "state": "live", "baseCcy": "ETH", "quoteCcy": "USDT"},
        ]}
        self.assertEqual(symbols(gc.get_okx_symbols, payload), ["btcusdt"])

    def test_bybit_v5_requires_trading(self):
        payload = {"result": {"list": [
            {"symbol": "BTCUSDT", "status": "Trading"},
            {"symbol": "NEWUSDT", "status": "PreLaunch"},
        ]}}
        self.assertEqual(symbols(gc.get_bybit_symbols, payload), ["btcusdt"])

    def test_gateio_requires_tradable(self):
        payload = [
            {"id": "BTC_USDT", "trade_status": "tradable"},
            {"id": "OLD_USDT", "trade_status": "untradable"},
        ]
        self.assertEqual(symbols(gc.get_gateio_symbols, payload), ["btcusdt"])

    def test_crypto_requires_tradable(self):
        payload = {"result": {"data": [
            {"symbol": "BTC_USDT", "tradable": True},
            {"symbol": "OLD_USDT", "tradable": False},
        ]}}
        self.assertEqual(symbols(gc.get_crypto_symbols, payload), ["btcusdt"])

    def test_btse_requires_active(self):
        payload = [
            {"symbol": "BTC-USDT", "isMarketOpenToSpot": True, "active": True},
            {"symbol": "OLD-USDT", "isMarketOpenToSpot": True, "active": False},
        ]
        self.assertEqual(symbols(gc.get_btse_symbols, payload), ["btcusdt"])

    def test_xt_requires_online(self):
        payload = {"result": {"symbols": [
            {"symbol": "btc_usdt", "state": "ONLINE", "tradingEnabled": True, "openapiEnabled": True},
            {"symbol": "old_usdt", "state": "OFFLINE", "tradingEnabled": True, "openapiEnabled": True},
        ]}}
        self.assertEqual(symbols(gc.get_xt_symbols, payload), ["btcusdt"])

    def test_no_coinex_loader(self):
        self.assertNotIn("coinex", gc.SYMBOL_LOADERS)


class StoreSymbolsTest(unittest.TestCase):
    def run_store(self, loaders):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d)
        urls_path = os.path.join(d, "urls.json")
        out = os.path.join(d, "tmp", "symbols.json")
        with open(urls_path, "w") as f:
            json.dump({k: "u" for k in loaders}, f)
        self.stderr = io.StringIO()
        with mock.patch.object(gc, "SYMBOL_LOADERS", loaders), \
                mock.patch("sys.stderr", self.stderr), \
                mock.patch("sys.stdout", io.StringIO()):
            gc.store_symbols(urls_path, out)
        return out

    def test_unreachable_provider_is_skipped_and_cache_marked_stale(self):
        def unreachable(url):
            return gc.load_json_from_url(url)
        with mock.patch.object(gc.requests, "get", side_effect=gc.requests.ConnectionError("dns")):
            out = self.run_store({"good": lambda url: ["btcusdt"], "bad": unreachable})
        with open(out) as f:
            self.assertEqual(json.load(f), {"good": ["btcusdt"]})
        self.assertTrue(gc.symbols_cache_is_stale(out))
        self.assertIn("WARNING: bad symbols not loaded", self.stderr.getvalue())
        self.assertIn("no symbols for bad", self.stderr.getvalue())

    def test_empty_provider_is_skipped(self):
        out = self.run_store({"good": lambda url: ["btcusdt"], "empty": lambda url: []})
        with open(out) as f:
            self.assertEqual(json.load(f), {"good": ["btcusdt"]})
        self.assertTrue(gc.symbols_cache_is_stale(out))

    def test_parse_valueerror_aborts(self):
        # only fetch errors skip a provider; errors while parsing abort
        def loader(url):
            raise ValueError("bad parse")
        with self.assertRaises(ValueError):
            self.run_store({"x": loader})

    def test_all_ok_cache_is_fresh(self):
        out = self.run_store({"good": lambda url: ["btcusdt"]})
        self.assertFalse(gc.symbols_cache_is_stale(out))

    def test_schema_change_aborts(self):
        # missing status field must not silently yield an empty provider
        def loader(url):
            return symbols(gc.get_bitget_symbols, {"data": [{"symbol": "BTCUSDT"}]})
        with self.assertRaises(KeyError):
            self.run_store({"bitget": loader})


class CacheTest(unittest.TestCase):
    def test_staleness(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "symbols.json")
            self.assertTrue(gc.symbols_cache_is_stale(p))
            open(p, "w").close()
            self.assertFalse(gc.symbols_cache_is_stale(p))
            old = time.time() - (gc.SYMBOLS_MAX_AGE_HOURS + 1) * 3600
            os.utime(p, (old, old))
            self.assertTrue(gc.symbols_cache_is_stale(p))
            future = time.time() + 3600
            os.utime(p, (future, future))
            self.assertTrue(gc.symbols_cache_is_stale(p))


class ReplaceConfigTest(unittest.TestCase):
    def test_keeps_feeds_of_unavailable_providers(self):
        prev = {
            "name": "BTC-USDT", "fetchInterval": 1, "aggregateInterval": 2, "submitInterval": 3,
            "feeds": [
                {"name": "naver:BTC-USDT", "definition": {"url": "x"}},
                gc.make_wss_object("xt", "btc", "usdt"),
                gc.make_wss_object("bingx", "btc", "usdt"),
            ],
        }
        new_feeds = [gc.make_wss_object("binance", "btc", "usdt")]
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "BTC-USDT.json"), "w") as f:
                json.dump(prev, f)
            gc.replace_config_file(d, "BTC-USDT", new_feeds, {"xt"})
            with open(os.path.join(d, "BTC-USDT.json")) as f:
                names = [x["name"] for x in json.load(f)["feeds"]]
        # bingx loaded and no longer lists the pair -> removed;
        # xt failed to load -> kept
        self.assertEqual(names, ["naver:BTC-USDT", "xt-wss:BTC-USDT", "binance-wss:BTC-USDT"])

    def test_keeps_pair_level_settings(self):
        prev = {
            "name": "WAVES-KRW", "fetchInterval": 1, "aggregateInterval": 2, "submitInterval": 3,
            "feedDataFreshness": 60000, "priceSource": "mid",
            "feeds": [gc.make_wss_object("upbit", "waves", "krw")],
        }
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "WAVES-KRW.json"), "w") as f:
                json.dump(prev, f)
            gc.replace_config_file(d, "WAVES-KRW", [gc.make_wss_object("bithumb", "waves", "krw")])
            with open(os.path.join(d, "WAVES-KRW.json")) as f:
                out = json.load(f)
        self.assertEqual(out["priceSource"], "mid")
        self.assertEqual(out["feedDataFreshness"], 60000)
        self.assertEqual((out["fetchInterval"], out["aggregateInterval"], out["submitInterval"]), (1, 2, 3))
        self.assertEqual([x["name"] for x in out["feeds"]], ["bithumb-wss:WAVES-KRW"])

    def test_keeps_category_and_sets_crypto_on_new_files(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "SGD-USD.json"), "w") as f:
                json.dump({"name": "SGD-USD", "category": "fx", "feeds": []}, f)
            gc.replace_config_file(d, "SGD-USD", [])
            gc.update_or_make_config_file(d, "SGD-USD", [])
            with open(os.path.join(d, "SGD-USD.json")) as f:
                self.assertEqual(json.load(f)["category"], "fx")
            for fn in (gc.replace_config_file, gc.update_or_make_config_file):
                name = "NEW%d-USDT" % id(fn)
                fn(d, name, [gc.make_wss_object("binance", "new", "usdt")])
                with open(os.path.join(d, name + ".json")) as f:
                    self.assertEqual(json.load(f)["category"], "crypto")


class LoadArgsTest(unittest.TestCase):
    def test_bool_flags_default_false(self):
        args = gc.load_args([])
        self.assertFalse(args.refresh)
        self.assertFalse(args.onlysymbols)
        self.assertFalse(args.replace)

    def test_bool_flags_parse_true_false(self):
        for flag in ("refresh", "onlysymbols", "replace"):
            for raw, want in (("true", True), ("True", True), (" true ", True), ("false", False), ("FALSE", False)):
                with self.subTest(flag=flag, raw=raw):
                    args = gc.load_args([f"--{flag}", raw])
                    self.assertIs(getattr(args, flag), want)

    def test_bool_flags_reject_other_values(self):
        for flag in ("refresh", "onlysymbols", "replace"):
            for raw in ("0", "1", "yes", ""):
                with self.subTest(flag=flag, raw=raw), \
                        mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                    gc.load_args([f"--{flag}", raw])


if __name__ == "__main__":
    unittest.main()
