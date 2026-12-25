# -*- coding: utf-8 -*-
"""免費數據層核心單元測試（不需網絡）。在 backend 目錄執行：python -m unittest test_core -v"""
from __future__ import annotations

import unittest

import pandas as pd

import free_data as fd
from config import Settings
from signals import analyze_breakout


class TestCodeHelpers(unittest.TestCase):
    def test_code_conversion(self):
        self.assertEqual(fd.code_to_5("HK.00021"), "00021")
        self.assertEqual(fd.code_to_5("700"), "00700")
        self.assertEqual(fd.code_to_hk(21), "HK.00021")
        self.assertEqual(fd.code_to_hk("09988"), "HK.09988")
        with self.assertRaises(ValueError):
            fd.code_to_5("abc")


class TestSettings(unittest.TestCase):
    def test_old_futu_settings_migrated(self):
        old = {
            "futu_host": "127.0.0.1",
            "futu_port": 11111,
            "snapshot_batch_size": 200,
            "kline_batch_pause_sec": 0.2,
            "max_market_cap_hkd": 300_000_000,
            "min_market_cap_hkd": 500_000_000,
        }
        s = Settings.from_dict(old)
        self.assertEqual(s.data_source_order, "tencent_sina")
        self.assertFalse(hasattr(s, "futu_host"))
        self.assertEqual(s.max_market_cap_hkd, 500_000_000)
        self.assertEqual(s.min_market_cap_hkd, 300_000_000)  # 自動對調
        self.assertGreaterEqual(s.kline_batch_pause_sec, 0.0)

    def test_source_order_sanitized(self):
        s = Settings.from_dict({"data_source_order": "eastmoney, tencent_sina ,bogus"})
        self.assertEqual(s.data_source_order, "eastmoney,tencent_sina")
        s2 = Settings.from_dict({"data_source_order": "bogus"})
        self.assertEqual(s2.data_source_order, "tencent_sina")


class TestCacheCompat(unittest.TestCase):
    def test_normalize_legacy_futu_cache(self):
        legacy = pd.DataFrame(
            {
                "code": ["HK.00021", "HK.00021"],
                "name": ["大中華控股", "大中華控股"],
                "time_key": ["2026-12-17 00:00:00", "2026-12-18 00:00:00"],
                "open": [0.052, 0.051],
                "close": [0.056, 0.051],
                "high": [0.057, 0.051],
                "low": [0.051, 0.051],
                "volume": [30000.0, 100000.0],
                "turnover": [1700.0, 5100.0],
                "change_rate": [7.69, -8.93],
                "date": ["2026-12-17", "2026-12-18"],
            }
        )
        out = fd.normalize_cache_df(legacy, code="00021")
        self.assertEqual(len(out), 2)
        self.assertIn("amount", out.columns)
        self.assertIn("source", out.columns)
        self.assertEqual(out["source"].iloc[-1], "futu_legacy")
        self.assertEqual(out["amount"].iloc[-1], 5100.0)  # 舊 turnover = 成交額
        self.assertEqual(out["date"].iloc[-1], "2026-12-18")
        self.assertEqual(out["code"].iloc[-1], "HK.00021")


class TestOhlcSanitize(unittest.TestCase):
    def test_envelope_fix(self):
        df = pd.DataFrame(
            {
                "date": ["2026-12-17", "2026-12-18"],
                "name": ["X", "X"],
                "open": [10.0, 5.59],
                "high": [10.5, 5.66],
                "low": [9.8, 5.60],  # low > open → 修正為 5.59
                "close": [10.2, 5.63],
                "amplitude": [7.0, 1.07],
                "source": ["eastmoney_qfq", "eastmoney_qfq"],
            }
        )
        out = fd._sanitize_ohlc(df)
        self.assertAlmostEqual(out["low"].iloc[1], 5.59)
        self.assertGreaterEqual(out["high"].iloc[1], max(out["open"].iloc[1], out["close"].iloc[1]))
        self.assertLessEqual(out["low"].iloc[1], min(out["open"].iloc[1], out["close"].iloc[1]))
        self.assertAlmostEqual(out["amplitude"].iloc[1], 0.69, places=2)


class TestSignal(unittest.TestCase):
    def test_breakout_triggers(self):
        rows = []
        # 25 日橫行 10.0–10.5，最後一日放量突破
        for i in range(25):
            rows.append({"open": 10.2, "high": 10.5, "low": 10.0, "close": 10.3, "volume": 100000})
        rows.append({"open": 10.4, "high": 11.0, "low": 10.4, "close": 10.8, "volume": 350000})
        res = analyze_breakout(pd.DataFrame(rows), Settings())
        self.assertTrue(res.triggered, res.reason)
        self.assertGreater(res.metrics["volume_ratio"], 2.0)


if __name__ == "__main__":
    unittest.main()
