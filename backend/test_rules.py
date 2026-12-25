# -*- coding: utf-8 -*-
"""規則引擎 / Excel 設定 / DB 遷移單元測試（不需網絡）。在 backend 目錄執行：
python -m unittest test_rules -v
"""
from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import pandas as pd

import db as dbm
import rules
from rules import config_io
from rules.base import ParamDef, parse_param_value, parse_params_text, resolve_params
from rules.engine import Condition, StockContext, Strategy, evaluate_strategy, prefilter_strategy
from rules.service import default_strategy_from_settings
from config import Settings


class TestParamParsing(unittest.TestCase):
    def test_units(self):
        pct = ParamDef("x", "x", "float", 0.0, "pct")
        self.assertAlmostEqual(parse_param_value(pct, "15%"), 0.15)
        self.assertAlmostEqual(parse_param_value(pct, "0.15"), 0.15)
        self.assertAlmostEqual(parse_param_value(pct, 15), 0.15)
        self.assertAlmostEqual(parse_param_value(pct, "-10%"), -0.10)
        hkd = ParamDef("x", "x", "float", 0.0, "hkd")
        self.assertAlmostEqual(parse_param_value(hkd, "3億"), 300_000_000)
        self.assertAlmostEqual(parse_param_value(hkd, "500萬"), 5_000_000)
        self.assertAlmostEqual(parse_param_value(hkd, "1,234,567"), 1_234_567)
        days = ParamDef("d", "d", "int", 20, "days", 2, 500)
        self.assertEqual(parse_param_value(days, "15"), 15)
        ratio = ParamDef("r", "r", "float", 2.0, "ratio")
        self.assertAlmostEqual(parse_param_value(ratio, "2.5x"), 2.5)
        with self.assertRaises(ValueError):
            parse_param_value(days, "2.5")

    def test_params_text(self):
        d = parse_params_text("min=0; max=3億；range_pct_max=30%\nvolume_multiplier=1.2")
        self.assertEqual(d["min"], "0")
        self.assertEqual(d["max"], "3億")
        self.assertEqual(d["range_pct_max"], "30%")
        self.assertEqual(d["volume_multiplier"], "1.2")
        with self.assertRaises(ValueError):
            parse_params_text("min 0")

    def test_unknown_param(self):
        rule = rules.get_rule("market_cap")
        params, errs = resolve_params(rule, {"min": "0", "bogus": "1"})
        self.assertEqual(params["max"], 300_000_000.0)
        self.assertTrue(any("bogus" in e for e in errs))


class TestExcelConfig(unittest.TestCase):
    def test_roundtrip_default(self):
        st = default_strategy_from_settings(Settings())
        data = config_io.workbook_bytes([st])
        parsed = config_io.parse_excel_bytes(data, "mem.xlsx")
        self.assertTrue(parsed.ok, parsed.errors)
        self.assertEqual(len(parsed.strategies), 1)
        got = parsed.strategies[0]
        self.assertEqual(got.id, "breakout")
        self.assertEqual(len(got.conditions), 4)
        breakout = [c for c in got.conditions if c.rule_type == "breakout"][0]
        self.assertEqual(breakout.params["consolidation_days"], 20)
        self.assertAlmostEqual(breakout.params["range_pct_max"], 0.15)
        self.assertAlmostEqual(breakout.params["volume_multiplier"], 2.0)

    def test_validation_errors(self):
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "策略"
        ws.append(config_io.STRATEGY_HEADERS)
        ws.append(["s1", "策略一", "Y", "OR", 5, ""])
        wc = wb.create_sheet("條件")
        wc.append(config_io.CONDITION_HEADERS)
        wc.append(["s1", "A", 1, "bogus_rule", "x=1", "Y", ""])
        wc.append(["s1", "A", 2, "market_cap", "bogus=1", "Y", ""])
        wc.append(["s1", "A", 3, "price_range", "min=1;2", "Y", ""])
        import io

        buf = io.BytesIO()
        wb.save(buf)
        parsed = config_io.parse_excel_bytes(buf.getvalue(), "bad.xlsx")
        self.assertFalse(parsed.ok)
        text = "\n".join(parsed.errors)
        self.assertIn("bogus_rule", text)
        self.assertIn("bogus", text)
        self.assertIn("第 4 行", text)

    def test_missing_sheet(self):
        import io
        from openpyxl import Workbook

        wb = Workbook()
        wb.active.title = "策略"
        buf = io.BytesIO()
        wb.save(buf)
        parsed = config_io.parse_excel_bytes(buf.getvalue(), "x.xlsx")
        self.assertFalse(parsed.ok)
        self.assertTrue(any("條件" in e for e in parsed.errors))


def _bars(n=30, base=10.0, last_close=None, last_vol=None):
    rows = []
    for i in range(n):
        rows.append({"open": base, "high": base * 1.02, "low": base * 0.99, "close": base, "volume": 100000})
    if last_close is not None:
        rows[-1] = {"open": base, "high": last_close * 1.01, "low": base, "close": last_close, "volume": last_vol or 100000}
    return pd.DataFrame(rows)


class TestEngine(unittest.TestCase):
    def test_and_within_group(self):
        st = Strategy(
            id="s", name="s", group_logic="OR",
            conditions=[
                Condition("A", 1, "market_cap", {"min": 0.0, "max": 300_000_000.0}),
                Condition("A", 2, "price_range", {"min": 1.0, "max": 0.0}),
            ],
        )
        ctx_ok = StockContext(code="HK.00001", market_cap_hkd=1e8, last_price=2.0)
        self.assertTrue(evaluate_strategy(st, ctx_ok).passed)
        ctx_bad = StockContext(code="HK.00001", market_cap_hkd=1e8, last_price=0.5)
        res = evaluate_strategy(st, ctx_bad)
        self.assertFalse(res.passed)
        self.assertIn("股價", res.reason)

    def test_or_between_groups(self):
        st = Strategy(
            id="s", name="s", group_logic="OR",
            conditions=[
                Condition("A", 1, "market_cap", {"min": 0.0, "max": 1e8}),
                Condition("B", 1, "price_range", {"min": 1.0, "max": 0.0}),
            ],
        )
        # 市值唔合格但股價合格 → OR 應該通過
        ctx = StockContext(code="HK.00001", market_cap_hkd=5e8, last_price=2.0)
        res = evaluate_strategy(st, ctx)
        self.assertTrue(res.passed)
        self.assertEqual(res.matched_group, "B")

    def test_and_between_groups(self):
        st = Strategy(
            id="s", name="s", group_logic="AND",
            conditions=[
                Condition("A", 1, "market_cap", {"min": 0.0, "max": 1e8}),
                Condition("B", 1, "price_range", {"min": 1.0, "max": 0.0}),
            ],
        )
        ctx = StockContext(code="HK.00001", market_cap_hkd=5e8, last_price=2.0)
        self.assertFalse(evaluate_strategy(st, ctx).passed)
        ctx2 = StockContext(code="HK.00001", market_cap_hkd=5e7, last_price=2.0)
        self.assertTrue(evaluate_strategy(st, ctx2).passed)

    def test_prefilter_states(self):
        st = Strategy(
            id="s", name="s", group_logic="OR",
            conditions=[
                Condition("A", 1, "market_cap", {"min": 0.0, "max": 3e8}),
                Condition("A", 2, "breakout", {"consolidation_days": 20, "range_pct_max": 0.15, "breakout_buffer_pct": 0.01, "volume_lookback_days": 20, "volume_multiplier": 2.0}),
            ],
        )
        ctx_dead = StockContext(code="HK.00001", market_cap_hkd=5e8, last_price=1.0)
        self.assertEqual(prefilter_strategy(st, ctx_dead).state, "dead")
        ctx_need = StockContext(code="HK.00001", market_cap_hkd=1e8, last_price=1.0)
        self.assertEqual(prefilter_strategy(st, ctx_need).state, "need_kline")

        snap_only = Strategy(
            id="snap", name="snap", group_logic="OR",
            conditions=[Condition("A", 1, "market_cap", {"min": 0.0, "max": 3e8})],
        )
        self.assertEqual(prefilter_strategy(snap_only, ctx_need).state, "pass_snapshot")

    def test_breakout_rule_and_momentum_volume(self):
        df = _bars(25, 10.0)
        df.loc[len(df)] = {"open": 10.4, "high": 11.0, "low": 10.4, "close": 10.8, "volume": 350000}
        ctx = StockContext(code="HK.00001", kline=df, market_cap_hkd=1e8, last_price=10.8)
        brk = rules.get_rule("breakout")
        params, errs = resolve_params(brk, {"consolidation_days": "25", "range_pct_max": "15%", "breakout_buffer_pct": "1%", "volume_lookback_days": "20", "volume_multiplier": "2"})
        self.assertEqual(errs, [])
        res = brk.evaluate(ctx, params)
        self.assertTrue(res.passed, res.reason)
        self.assertGreater(res.metrics["volume_ratio"], 2.0)

        mom = rules.get_rule("momentum")
        mparams, merrs = resolve_params(mom, {"days": "20", "min_pct": "5%", "max_pct": "0"})
        self.assertEqual(merrs, [])
        mres = mom.evaluate(ctx, mparams)
        self.assertTrue(mres.passed, mres.reason)
        self.assertAlmostEqual(mres.metrics["return_pct"], 0.08)

        vs = rules.get_rule("volume_spike")
        vparams, verrs = resolve_params(vs, {"lookback_days": "20", "min_ratio": "2"})
        self.assertEqual(verrs, [])
        vres = vs.evaluate(ctx, vparams)
        self.assertTrue(vres.passed, vres.reason)


class TestVolumeStability(unittest.TestCase):
    """volume_stability：月內每日成交量水平穩定（撇除最低日、±偏差、穩定日比例、例外日上限）。"""

    @classmethod
    def setUpClass(cls):
        cls.rule = rules.get_rule("volume_stability")
        cls.base, errs = resolve_params(cls.rule, {})
        assert not errs

    def _ctx(self, rows, shares=500_000_000, snapshot=None, market_cap=1e8, last_price=1.0):
        df = pd.DataFrame(
            [
                {"date": d, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": v}
                for d, v in rows
            ]
        )
        snap = {"total_shares": shares} if snapshot is None else snapshot
        return StockContext(
            code="HK.01851", kline=df, snapshot=snap,
            market_cap_hkd=market_cap, last_price=last_price,
        )

    @staticmethod
    def _month_rows(volumes, year=2026, month=11, next_month_volume=400_000):
        rows = [(f"{year}-{month:02d}-{i + 1:02d}", v) for i, v in enumerate(volumes)]
        if next_month_volume is not None:
            ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
            rows.append((f"{ny}-{nm:02d}-01", next_month_volume))
        return rows

    def test_01851_nov_pass(self):
        # 01851 2026-11 實際成交量（股），總股本 5 億
        vols = [
            354000, 362000, 372000, 378000, 388000, 604000, 406000, 386000, 374190,
            380000, 364000, 394000, 420000, 368000, 398000, 368000, 380000, 413696,
            494000, 402000, 404000,
        ]
        res = self.rule.evaluate(self._ctx(self._month_rows(vols)), self.base)
        self.assertTrue(res.passed, res.reason)
        mo = res.metrics["months"][0]
        self.assertEqual(mo["month"], "2026-11")
        self.assertEqual(mo["days"], 21)
        self.assertEqual(mo["dropped_days"], 2)
        self.assertEqual(mo["remaining_days"], 19)
        self.assertEqual(mo["stable_days"], 18)
        self.assertEqual(mo["outlier_days"], 1)
        self.assertAlmostEqual(mo["median_volume"], 388000)
        self.assertIn("18/19", res.reason)
        self.assertIn("2026-11", res.reason)

    def test_01851_oct_fail(self):
        vols = [
            922000, 606000, 454000, 2720000, 1868000, 650000, 474000, 418000, 462000,
            640000, 884000, 500000, 1074000, 434000, 348000, 1344000, 420000, 944000,
            522000, 324000,
        ]
        rows = [(f"2026-10-{i + 1:02d}", v) for i, v in enumerate(vols)]
        rows.append(("2026-11-02", 400000))  # 令 10 月成為最近一個完整曆月
        res = self.rule.evaluate(self._ctx(rows), self.base)
        self.assertFalse(res.passed)
        mo = res.metrics["months"][0]
        self.assertEqual(mo["month"], "2026-10")
        self.assertFalse(mo["passed"])
        self.assertIn("成交穩定", res.reason)

    def test_outlier_limit_and_ratio(self):
        # 14 日 100k + 6 日 1M；撇除最低 2 日後：12 正常 + 6 爆量，中位 100k
        vols = [100000] * 14 + [1000000] * 6
        ctx = self._ctx(self._month_rows(vols))
        res = self.rule.evaluate(ctx, self.base)
        self.assertFalse(res.passed)
        self.assertIn("6 日", res.reason)  # 例外 6 日 > 5 日
        p6, errs = resolve_params(self.rule, {"max_outlier_days": "6"})
        self.assertEqual(errs, [])
        self.assertTrue(self.rule.evaluate(ctx, p6).passed)
        p50, errs = resolve_params(self.rule, {"min_stable_ratio": "50%", "max_outlier_days": "99"})
        self.assertEqual(errs, [])
        self.assertTrue(self.rule.evaluate(ctx, p50).passed)  # 10/18 = 55.6% ≥ 50%
        p70, errs = resolve_params(self.rule, {"min_stable_ratio": "70%", "max_outlier_days": "99"})
        self.assertFalse(self.rule.evaluate(ctx, p70).passed)  # 55.6% < 70%

    def test_deviation_and_drop_lowest(self):
        vols = [100000, 100000, 100000, 100000, 100000, 100000, 150000, 150000, 150000, 150000]
        ctx = self._ctx(self._month_rows(vols))
        p_base = self.rule.evaluate(ctx, self.base)  # 撇除 2 個 100k → 中位 125k；30% = 87.5k–162.5k → 全部 8/8 穩定
        self.assertTrue(p_base.passed, p_base.reason)
        p_nodrop, _ = resolve_params(self.rule, {"drop_lowest_days": "0"})
        res_nd = self.rule.evaluate(ctx, p_nodrop)  # 10 日：中位 100k，150k 4 日超出 → 穩定 6/10 = 60% 通過
        self.assertTrue(res_nd.passed, res_nd.reason)
        self.assertEqual(res_nd.metrics["months"][0]["dropped_days"], 0)
        self.assertEqual(res_nd.metrics["months"][0]["stable_days"], 6)
        p_tight, _ = resolve_params(self.rule, {"drop_lowest_days": "0", "deviation_pct": "10%"})
        res_t = self.rule.evaluate(ctx, p_tight)  # 6/10 = 60% 剛好達標？10% 只 100k 穩定 = 6 日（4 個 150k 例外 ≤5）→ 通過
        self.assertTrue(res_t.passed, res_t.reason)

    def test_include_current_month_and_min_days(self):
        vols = [
            354000, 362000, 372000, 378000, 388000, 604000, 406000, 386000, 374190,
            380000, 364000, 394000, 420000, 368000, 398000, 368000, 380000, 413696,
            494000, 402000, 404000,
        ]
        dec_vols = [100_000, 1_000_000, 100_000, 1_000_000, 100_000, 1_000_000, 100_000, 1_000_000, 100_000, 100_000]
        rows = [(f"2026-11-{i + 1:02d}", v) for i, v in enumerate(vols)] + [
            (f"2026-12-{i + 1:02d}", v) for i, v in enumerate(dec_vols)
        ]
        ctx = self._ctx(rows)
        p_inc, _ = resolve_params(self.rule, {"include_current_month": "Y", "min_days_per_month": "0"})
        res = self.rule.evaluate(ctx, p_inc)
        self.assertFalse(res.passed)
        self.assertIn("2026-12", res.reason)
        p_min_days, _ = resolve_params(self.rule, {"min_days_per_month": "10"})
        short = self._ctx(self._month_rows([400000] * 5))
        res_md = self.rule.evaluate(short, p_min_days)
        self.assertFalse(res_md.passed)
        self.assertIn("最少 10 日", res_md.reason)

    def test_shares_fallback_and_prefilter(self):
        rows = self._month_rows([400000] * 20)
        ctx_no_shares = self._ctx(rows, snapshot={}, market_cap=50_000_000, last_price=0.1)  # shares=5e8
        res = self.rule.evaluate(ctx_no_shares, self.base)
        self.assertTrue(res.passed, res.reason)
        self.assertAlmostEqual(res.metrics["shares"], 500_000_000)
        st = Strategy(
            id="vs", name="vs",
            conditions=[Condition("A", 1, "volume_stability", self.base)],
        )
        ctx_snap = StockContext(
            code="HK.01851", snapshot={"total_shares": 500_000_000}, market_cap_hkd=1e8, last_price=1.0
        )
        self.assertEqual(prefilter_strategy(st, ctx_snap).state, "need_kline")


class TestAvgTurnover(unittest.TestCase):
    """avg_turnover：每月平均每日換手率 =（月總成交量 ÷ 交易日）÷ 總股本；嚴格 > 下限。"""

    @classmethod
    def setUpClass(cls):
        cls.rule = rules.get_rule("avg_turnover")
        cls.base, errs = resolve_params(cls.rule, {})
        assert not errs

    def _ctx(self, rows, shares=1_000_000_000, snapshot=None, market_cap=1e8, last_price=1.0):
        df = pd.DataFrame(
            [
                {"date": d, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": v}
                for d, v in rows
            ]
        )
        snap = {"total_shares": shares} if snapshot is None else snapshot
        return StockContext(
            code="HK.00001", kline=df, snapshot=snap,
            market_cap_hkd=market_cap, last_price=last_price,
        )

    @staticmethod
    def _rows(total_volume, days=20, year=2026, month=11, next_month_volume=0):
        base = total_volume // days
        vols = [base] * days
        vols[-1] += total_volume - sum(vols)
        rows = [(f"{year}-{month:02d}-{i + 1:02d}", v) for i, v in enumerate(vols)]
        ny, nm = (year + 1, 1) if month == 12 else (year, month + 1)
        rows.append((f"{ny}-{nm:02d}-01", next_month_volume))
        return rows

    def test_01851_nov_pass(self):
        vols = [
            354000, 362000, 372000, 378000, 388000, 604000, 406000, 386000, 374190,
            380000, 364000, 394000, 420000, 368000, 398000, 368000, 380000, 413696,
            494000, 402000, 404000,
        ]
        rows = [(f"2026-11-{i + 1:02d}", v) for i, v in enumerate(vols)] + [("2026-12-01", 402000)]
        res = self.rule.evaluate(self._ctx(rows, shares=500_000_000), self.base)
        self.assertTrue(res.passed, res.reason)
        mo = res.metrics["months"][0]
        self.assertEqual(mo["month"], "2026-11")
        self.assertEqual(mo["days"], 21)
        expected = (sum(vols) / 21) / 500_000_000
        self.assertAlmostEqual(mo["avg_turnover"], expected, places=9)
        self.assertAlmostEqual(expected, 0.000801, places=5)
        self.assertIn("0.080%", res.reason)

    def test_strict_greater_than_min(self):
        # shares=1e9；20 日總量 10,000,000 → 平均 500,000 → 剛好 0.050%（嚴格 > 0.05% → 失敗）
        ctx_eq = self._ctx(self._rows(10_000_000, days=20))
        res_eq = self.rule.evaluate(ctx_eq, self.base)
        self.assertFalse(res_eq.passed)
        self.assertIn("未高於 0.050%", res_eq.reason)
        # 20 日總量 10,100,000 → 平均 505,000 → 0.0505% → 通過
        ctx_gt = self._ctx(self._rows(10_100_000, days=20))
        res_gt = self.rule.evaluate(ctx_gt, self.base)
        self.assertTrue(res_gt.passed, res_gt.reason)

    def test_max_avg_and_unlimited(self):
        ctx_hi = self._ctx(self._rows(30_000_000, days=20))  # 平均 1.5M = 0.15% > 0.12%
        res = self.rule.evaluate(ctx_hi, self.base)
        self.assertFalse(res.passed)
        self.assertIn("> 上限 0.120%", res.reason)
        p_nomax, errs = resolve_params(self.rule, {"max_avg_pct": "0"})
        self.assertEqual(errs, [])
        self.assertTrue(self.rule.evaluate(ctx_hi, p_nomax).passed)
        p_high, _ = resolve_params(self.rule, {"max_avg_pct": "0.2%"})
        self.assertTrue(self.rule.evaluate(ctx_hi, p_high).passed)

    def test_include_current_month_and_min_days(self):
        rows = [(f"2026-11-{i + 1:02d}", 500_000) for i in range(20)] + [("2026-12-01", 10_000_000)]
        ctx = self._ctx(rows)
        p_inc, _ = resolve_params(self.rule, {"include_current_month": "Y"})
        res = self.rule.evaluate(ctx, p_inc)
        self.assertFalse(res.passed)
        self.assertIn("2026-12", res.reason)
        p_min, _ = resolve_params(self.rule, {"min_days_per_month": "10"})
        short = self._ctx(self._rows(10_000_000, days=5))
        res_md = self.rule.evaluate(short, p_min)
        self.assertFalse(res_md.passed)
        self.assertIn("最少 10 日", res_md.reason)

    def test_multi_month_all_must_pass(self):
        oct_ok = [(f"2026-10-{i + 1:02d}", 520_000) for i in range(20)]  # 平均 0.052% > 0.05%
        nov_bad = [(f"2026-11-{i + 1:02d}", 100_000) for i in range(20)]
        rows = oct_ok + nov_bad + [("2026-12-01", 500_000)]
        p2, _ = resolve_params(self.rule, {"lookback_months": "2"})
        res = self.rule.evaluate(self._ctx(rows), p2)
        self.assertFalse(res.passed)
        self.assertIn("2026-11", res.reason)

    def test_shares_fallback_and_prefilter(self):
        rows = self._rows(12_000_000, days=20)  # 平均 600k；fallback shares=1e9 → 0.06%
        ctx_fb = self._ctx(rows, snapshot={}, market_cap=100_000_000, last_price=0.1)
        res = self.rule.evaluate(ctx_fb, self.base)
        self.assertTrue(res.passed, res.reason)
        self.assertAlmostEqual(res.metrics["shares"], 1_000_000_000)
        st = Strategy(
            id="at", name="at",
            conditions=[Condition("A", 1, "avg_turnover", self.base)],
        )
        ctx_snap = StockContext(
            code="HK.00001", snapshot={"total_shares": 1e9}, market_cap_hkd=1e8, last_price=1.0
        )
        self.assertEqual(prefilter_strategy(st, ctx_snap).state, "need_kline")


class TestSignalsMigration(unittest.TestCase):
    def test_old_signals_table_rebuilt(self):
        tmp = Path(tempfile.mkdtemp()) / "old.db"
        conn = sqlite3.connect(str(tmp))
        conn.executescript(
            """
            CREATE TABLE signals (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id INTEGER, code TEXT NOT NULL, name TEXT,
              signal_date TEXT NOT NULL, market_cap_hkd REAL, close_price REAL,
              breakout_level REAL, breakout_pct REAL, volume REAL, avg_volume REAL,
              volume_ratio REAL, range_pct REAL, consolidation_days INTEGER,
              reason_json TEXT, created_at TEXT NOT NULL,
              UNIQUE(code, signal_date)
            );
            INSERT INTO signals (run_id, code, name, signal_date, close_price, reason_json, created_at)
            VALUES (1, 'HK.03913', 'test', '2026-12-18', 1.23, '{"summary":"x"}', '2026-12-18T00:00:00+00:00');
            """
        )
        conn.commit()
        conn.close()
        dbm.init_db(tmp)
        conn = sqlite3.connect(str(tmp))
        cols = [r[1] for r in conn.execute("PRAGMA table_info(signals)").fetchall()]
        self.assertIn("strategy_id", cols)
        self.assertIn("metrics_json", cols)
        row = conn.execute("SELECT code, strategy_id, signal_date FROM signals").fetchone()
        self.assertEqual(row, ("HK.03913", "breakout", "2026-12-18"))
        # 新 unique 容許同 code 同日唔同策略
        conn.execute(
            "INSERT INTO signals (code, name, signal_date, strategy_id, created_at) VALUES ('HK.03913','test','2026-12-18','other','2026-12-18T00:00:00+00:00')"
        )
        conn.commit()
        conn.close()


if __name__ == "__main__":
    unittest.main()
