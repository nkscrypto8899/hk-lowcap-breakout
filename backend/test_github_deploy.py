# -*- coding: utf-8 -*-
"""GitHub 部署層單元測試：訊號格式化、Telegram 訊息、state 去重、靜態匯出。"""
from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path

import pandas as pd

import daily_job
import export_static
import notify
from config import Settings
from rules.engine import Condition, Strategy
from signal_format import format_signal_row, merge_signal_history, signal_key

VOL_REASON_FULL = {
    "summary": "市值 41.58億 符合 0 – 50.00億；過去 1 個完整曆月：2026-11 撇除最低 2 日後 18/19 日成交穩定（94.7%，例外 1 日；中位換手率 0.078%）；過去 1 個完整曆月：2026-11 平均每日換手率 0.080%（> 0.050%、≤ 0.120%，21 個交易日）",
    "strategy_id": "volume_stable",
    "strategy_name": "成交量穩定（每日水平 + 平均換手率）",
    "matched_group": "A",
    "months_checked": 1,
    "overall_stable_ratio": 18 / 19,
    "conditions": [
        {
            "rule_type": "volume_stability",
            "label": "成交量穩定",
            "passed": True,
            "reason": "ok",
            "metrics": {
                "months_checked": 1,
                "overall_stable_ratio": 18 / 19,
                "months": [
                    {
                        "month": "2026-11",
                        "days": 21,
                        "dropped_days": 2,
                        "remaining_days": 19,
                        "stable_days": 18,
                        "stable_ratio": 18 / 19,
                        "outlier_days": 1,
                        "median_turnover": 0.00078,
                    }
                ],
            },
        },
        {
            "rule_type": "avg_turnover",
            "label": "平均換手率",
            "passed": True,
            "reason": "ok",
            "metrics": {
                "months_checked": 1,
                "months": [{"month": "2026-11", "days": 21, "avg_turnover": 0.000801}],
            },
        },
    ],
}


def _vol_row(reason: dict | None = None) -> dict:
    reason = reason if reason is not None else VOL_REASON_FULL
    metrics = {
        k: v
        for k, v in reason.items()
        if k not in ("summary", "conditions", "strategy_id", "strategy_name", "matched_group")
    }
    return {
        "id": 104,
        "run_id": 17,
        "strategy_id": "volume_stable",
        "code": "HK.01851",
        "name": "银杏教育",
        "signal_date": "2026-12-24",
        "market_cap_hkd": 4_157_500_000.0,
        "close_price": 8.315,
        "reason_json": json.dumps(reason, ensure_ascii=False),
        "metrics_json": json.dumps(metrics, ensure_ascii=False),
    }


def _breakout_row() -> dict:
    reason = {
        "summary": "橫行盤整後放量向上突破",
        "strategy_id": "breakout",
        "strategy_name": "低市值橫行突破",
        "matched_group": "A",
        "conditions": [],
        "breakout_pct": 0.052,
        "volume_ratio": 2.34,
        "range_pct": 0.12,
        "volume": 1000000.0,
        "avg_volume": 400000.0,
    }
    metrics = {
        k: v
        for k, v in reason.items()
        if k not in ("summary", "conditions", "strategy_id", "strategy_name", "matched_group")
    }
    return {
        "id": 105,
        "run_id": 17,
        "strategy_id": "breakout",
        "code": "HK.01379",
        "name": "温岭工量刃具",
        "signal_date": "2026-12-24",
        "market_cap_hkd": 134_400_000.0,
        "close_price": 1.68,
        "reason_json": json.dumps(reason, ensure_ascii=False),
        "metrics_json": json.dumps(metrics, ensure_ascii=False),
    }


class TestSignalFormat(unittest.TestCase):
    def test_volume_stable_structured(self):
        item = format_signal_row(_vol_row(), {"volume_stable": "成交量穩定（每日水平 + 平均換手率）"})
        self.assertEqual(item["strategy_id"], "volume_stable")
        self.assertEqual(item["strategy_name"], "成交量穩定（每日水平 + 平均換手率）")
        d = item["details"]
        self.assertEqual(d["kind"], "volume_stable")
        self.assertEqual(d["month"], "2026-11")
        self.assertEqual(d["stable_days"], 18)
        self.assertEqual(d["remaining_days"], 19)
        self.assertEqual(d["outlier_days"], 1)
        self.assertAlmostEqual(d["stable_ratio"], 18 / 19)
        self.assertAlmostEqual(d["avg_turnover"], 0.000801)
        self.assertEqual(item["metric_main"], "穩定 18/19（94.7%）")
        self.assertIn("例外 1 日", item["metric_sub"])
        self.assertIn("平均換手 0.080%", item["metric_sub"])

    def test_volume_stable_legacy_summary_parse(self):
        legacy_reason = {
            "summary": VOL_REASON_FULL["summary"],
            "strategy_id": "volume_stable",
            "strategy_name": "成交量穩定（每日水平 + 平均換手率）",
        }
        row = _vol_row(legacy_reason)
        row["metrics_json"] = "{}"
        item = format_signal_row(row)
        d = item["details"]
        self.assertEqual(d["kind"], "volume_stable")
        self.assertEqual(d["month"], "2026-11")
        self.assertEqual(d["stable_days"], 18)
        self.assertEqual(d["remaining_days"], 19)
        self.assertEqual(d["outlier_days"], 1)
        self.assertAlmostEqual(d["stable_ratio"], 0.947, places=3)
        self.assertAlmostEqual(d["median_turnover"], 0.00078, places=6)
        self.assertAlmostEqual(d["avg_turnover"], 0.0008, places=6)

    def test_breakout_details(self):
        item = format_signal_row(_breakout_row(), {"breakout": "低市值橫行突破"})
        d = item["details"]
        self.assertEqual(d["kind"], "breakout")
        self.assertAlmostEqual(d["breakout_pct"], 0.052)
        self.assertAlmostEqual(d["volume_ratio"], 2.34)
        self.assertEqual(item["metric_main"], "突破 +5.2%")
        self.assertIn("量比 2.34x", item["metric_sub"])

    def test_merge_history_dedupe_and_cutoff(self):
        a = format_signal_row(_vol_row())
        b = dict(a)
        b["reason_summary"] = "更新後摘要"
        old = format_signal_row(_breakout_row())
        old["signal_date"] = "2025-01-01"
        merged = merge_signal_history([a, old], [b], keep_days=365, as_of="2026-12-24")
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["reason_summary"], "更新後摘要")
        self.assertEqual(signal_key(merged[0]), "volume_stable|HK.01851|2026-12-24")


class TestNotifyFormatting(unittest.TestCase):
    def setUp(self):
        self.vol = format_signal_row(_vol_row(), {"volume_stable": "成交量穩定（每日水平 + 平均換手率）"})
        self.brk = format_signal_row(_breakout_row(), {"breakout": "低市值橫行突破"})
        self.stats = {
            "candidates": 1756,
            "cached": 584,
            "downloaded": 1171,
            "failed": 1,
            "stale": 584,
            "signal_count": 15,
        }

    def test_daily_message_has_required_fields(self):
        msg = notify.build_daily_message(
            "2026-12-24", self.stats, [self.vol, self.brk], "https://example.github.io/repo/"
        )
        self.assertIn("2026-12-24（交易日）", msg)
        self.assertIn("候選 1,756 隻", msg)
        self.assertIn("快取 584", msg)
        self.assertIn("新下載 1,171", msg)
        self.assertIn("新訊號：2 個（2 個策略）", msg)
        self.assertIn("HK.01851 银杏教育", msg)
        self.assertIn("市值 41.58 億", msg)
        self.assertIn("收市 8.315", msg)
        self.assertIn("2026-11 穩定 18/19（94.7%）", msg)
        self.assertIn("例外 1 日", msg)
        self.assertIn("平均換手 0.080%", msg)
        self.assertIn("HK.01379 温岭工量刃具", msg)
        self.assertIn("突破 +5.2%", msg)
        self.assertIn("量比 2.34x", msg)
        self.assertIn("https://example.github.io/repo/", msg)

    def test_zero_signal_message_still_sends(self):
        msg = notify.build_daily_message("2026-12-25", self.stats, [], "https://x/")
        self.assertIn("新訊號：0 個", msg)
        self.assertIn("今日沒有新訊號", msg)
        self.assertIn("https://x/", msg)

    def test_split_message(self):
        text = "\n".join(f"line-{i:03d}-" + "x" * 30 for i in range(40))
        chunks = notify.split_message(text, limit=200)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c), 200)
        self.assertEqual("\n".join(chunks), text)
        long_single = "a" * 450
        chunks = notify.split_message(long_single, limit=200)
        self.assertEqual([len(c) for c in chunks], [200, 200, 50])


class _FakeResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestTelegramNotifier(unittest.TestCase):
    def test_unconfigured(self):
        n = notify.TelegramNotifier(bot_token="", chat_id="")
        res = n.send("hello")
        self.assertFalse(res.ok)
        self.assertTrue(res.config_missing)
        self.assertIn("TELEGRAM", res.error)

    def test_send_success_and_payload(self):
        calls = []

        def opener(req, timeout=20.0):
            calls.append((req, timeout))
            return _FakeResponse({"ok": True, "result": {"message_id": 77}})

        n = notify.TelegramNotifier(
            bot_token="123:ABC", chat_id="999", opener=opener, sleep=lambda s: None
        )
        res = n.send("每日摘要")
        self.assertTrue(res.ok)
        self.assertEqual(res.sent_chunks, 1)
        self.assertEqual(res.message_ids, [77])
        req = calls[0][0]
        self.assertIn("/bot123:ABC/sendMessage", req.full_url)
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["chat_id"], "999")
        self.assertEqual(body["text"], "每日摘要")
        self.assertTrue(body["disable_web_page_preview"])

    def test_retry_on_429_then_success(self):
        attempts = {"n": 0}
        sleeps = []

        def opener(req, timeout=20.0):
            attempts["n"] += 1
            if attempts["n"] == 1:
                body = json.dumps(
                    {"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 0.5}}
                ).encode("utf-8")
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", {}, io.BytesIO(body)
                )
            return _FakeResponse({"ok": True, "result": {"message_id": 1}})

        n = notify.TelegramNotifier(
            bot_token="123:ABC",
            chat_id="999",
            opener=opener,
            max_retries=3,
            sleep=lambda s: sleeps.append(s),
        )
        res = n.send("hi")
        self.assertTrue(res.ok)
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(sleeps, [0.5])

    def test_no_retry_on_400(self):
        attempts = {"n": 0}

        def opener(req, timeout=20.0):
            attempts["n"] += 1
            body = json.dumps({"ok": False, "description": "Bad Request: chat not found"}).encode()
            raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {}, io.BytesIO(body))

        n = notify.TelegramNotifier(
            bot_token="123:ABC", chat_id="999", opener=opener, sleep=lambda s: None
        )
        res = n.send("hi")
        self.assertFalse(res.ok)
        self.assertEqual(attempts["n"], 1)
        self.assertIn("chat not found", res.error)


class TestStateLogic(unittest.TestCase):
    def test_decide_notification_trade_date_dedupe(self):
        st = daily_job.default_state()
        send, _ = daily_job.decide_notification("2026-12-24", st)
        self.assertTrue(send)
        st["last_notified_trade_date"] = "2026-12-24"
        send, reason = daily_job.decide_notification("2026-12-24", st)
        self.assertFalse(send)
        self.assertIn("同一交易日", reason)
        send, _ = daily_job.decide_notification("2026-12-23", st)
        self.assertFalse(send)  # 假期／較舊交易日唔重複
        send, _ = daily_job.decide_notification("2026-12-28", st)
        self.assertTrue(send)  # 下一個交易日即使 0 訊號都 send
        send, _ = daily_job.decide_notification("2026-12-24", st, force=True)
        self.assertTrue(send)

    def test_select_new_signals_and_update_state(self):
        row = format_signal_row(_vol_row())
        st = daily_job.default_state()
        self.assertEqual(len(daily_job.select_new_signals([row], st)), 1)
        st = daily_job.update_state_after_notify(st, "2026-12-24", 17, [row], notified_at="2026-12-24T09:30:00+00:00")
        self.assertEqual(st["last_notified_trade_date"], "2026-12-24")
        self.assertEqual(st["notified_signal_keys"], ["volume_stable|HK.01851|2026-12-24"])
        self.assertEqual(daily_job.select_new_signals([row], st), [])
        self.assertEqual(len(daily_job.select_new_signals([row], st, force=True)), 1)

    def test_prune_signal_keys(self):
        keys = [
            "volume_stable|HK.00001|2026-01-01",
            "volume_stable|HK.00001|2026-01-01",
            "volume_stable|HK.00002|2026-12-01",
        ]
        out = daily_job.prune_signal_keys(keys, "2026-12-24", keep_days=120)
        self.assertEqual(out, ["volume_stable|HK.00002|2026-12-01"])

    def test_state_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            st = daily_job.load_state(p)
            self.assertIsNone(st["last_notified_trade_date"])
            st["last_notified_trade_date"] = "2026-12-24"
            daily_job.save_state(st, p)
            st2 = daily_job.load_state(p)
            self.assertEqual(st2["last_notified_trade_date"], "2026-12-24")

    def test_merge_runs_history(self):
        runs = [
            {"id": 1, "started_at": "2026-12-23T09:20:00+00:00", "status": "success"},
            {"id": 2, "started_at": "2026-12-24T09:20:00+00:00", "status": "running"},
        ]
        newer = [{"id": 2, "started_at": "2026-12-24T09:20:00+00:00", "status": "partial", "message": "done"}]
        merged = daily_job.merge_runs_history(runs, newer)
        self.assertEqual([r["started_at"] for r in merged], [
            "2026-12-24T09:20:00+00:00",
            "2026-12-23T09:20:00+00:00",
        ])
        self.assertEqual(merged[0]["status"], "partial")
        limited = daily_job.merge_runs_history(merged, [], limit=1)
        self.assertEqual(len(limited), 1)

    def test_prewarm_scope_expands_to_strategy_cap(self):
        st = Strategy(
            id="volume_stable",
            name="x",
            enabled=True,
            conditions=[
                Condition(rule_type="market_cap", params={"min": 0.0, "max": 5_000_000_000.0}),
            ],
        )
        s = daily_job.prewarm_settings(Settings(), [st])
        self.assertEqual(s.max_market_cap_hkd, 5_000_000_000.0)
        self.assertEqual(s.min_market_cap_hkd, 0.0)


class TestExportStatic(unittest.TestCase):
    def _write_cache(self, cache_dir: Path, code: str):
        hk = code.replace(".", "_")
        df = pd.DataFrame(
            [
                {
                    "code": code,
                    "name": "測試",
                    "time_key": "2026-12-23 00:00:00",
                    "open": 1.0,
                    "close": 1.1,
                    "high": 1.2,
                    "low": 0.9,
                    "volume": 1000.0,
                    "turnover": 1050.0,
                    "change_rate": 10.0,
                    "date": "2026-12-23",
                    "amount": 1050.0,
                    "amplitude": 30.0,
                    "change": 0.1,
                    "source": "tencent_sina_qfq",
                },
                {
                    "code": code,
                    "name": "測試",
                    "time_key": "2026-12-24 00:00:00",
                    "open": 1.1,
                    "close": 1.2,
                    "high": 1.3,
                    "low": 1.0,
                    "volume": 2000.0,
                    "turnover": 2400.0,
                    "change_rate": 9.09,
                    "date": "2026-12-24",
                    "amount": 2400.0,
                    "amplitude": 27.0,
                    "change": 0.1,
                    "source": "tencent_sina_qfq",
                },
            ]
        )
        df.to_csv(cache_dir / f"{hk}_3y.csv", index=False, encoding="utf-8-sig")

    def test_export_site_end_to_end(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            docs = root / "docs"
            cache = root / "cache"
            cache.mkdir()
            self._write_cache(cache, "HK.01851")
            # 預先放一個唔再用嘅舊日線檔，確認會清理
            (docs / "data" / "kline").mkdir(parents=True)
            (docs / "data" / "kline" / "HK.88888.json").write_text("{}", encoding="utf-8")
            tmpl = root / "index.html"
            tmpl.write_text(
                "<html><head><!--HKLC_STATIC_INJECT--></head><body>x</body></html>",
                encoding="utf-8",
            )
            guide = root / "guide.html"
            guide.write_text("<html>guide</html>", encoding="utf-8")

            vol = format_signal_row(_vol_row())
            vol2 = dict(vol)
            vol2["code"] = "HK.99999"
            brk = format_signal_row(_breakout_row())
            runs = [
                {"id": 7, "started_at": "2026-12-24T09:20:00+00:00", "status": "partial", "params_json": "{}", "message": "m2"},
                {"id": 6, "started_at": "2026-12-23T09:20:00+00:00", "status": "success", "params_json": "{}", "message": "m1"},
            ]
            rules_payload = {
                "ok": True,
                "excel_path": r"C:\Users\Admin\secret\data\rules.xlsx",
                "meta": {"source_path": r"C:\Users\Admin\secret\data\rules.xlsx", "imported_at": "2026-12-24T00:00:00+00:00"},
                "strategies": [],
                "rule_types": [],
                "errors": [],
                "warnings": [],
            }
            meta = {"latest_trade_date": "2026-12-24", "cache": {"files": 1}}
            info = export_static.export_site(
                docs,
                signals=[vol, vol2, brk],
                runs=runs,
                rules_payload=rules_payload,
                meta=meta,
                latest_errors=[{"code": "HK.01863", "stage": "kline/signal", "message": "失敗"}],
                cache_dir=cache,
                template_path=tmpl,
                guide_path=guide,
                settings=Settings(),
            )
            self.assertEqual(info["signals_count"], 3)
            self.assertEqual(info["runs_count"], 2)
            self.assertEqual(info["klines"]["written"], 1)
            self.assertIn("HK.99999", info["klines"]["missing"])
            self.assertIn("HK.01379", info["klines"]["missing"])

            html = (docs / "index.html").read_text(encoding="utf-8")
            self.assertIn("window.__HKLC_STATIC__", html)
            self.assertNotIn("<!--HKLC_STATIC_INJECT-->", html)
            self.assertTrue((docs / ".nojekyll").exists())
            self.assertEqual((docs / "guide.html").read_text(encoding="utf-8"), "<html>guide</html>")

            sigs = json.loads((docs / "data" / "signals.json").read_text(encoding="utf-8"))
            self.assertEqual(len(sigs), 3)
            self.assertEqual({s["strategy_id"] for s in sigs}, {"volume_stable", "breakout"})

            rules = json.loads((docs / "data" / "rules.json").read_text(encoding="utf-8"))
            self.assertEqual(rules["excel_path"], "data/rules.xlsx")
            self.assertEqual(rules["meta"]["source_path"], "data/rules.xlsx")
            self.assertNotIn(r"C:\Users", json.dumps(rules, ensure_ascii=False))

            static_runs = json.loads((docs / "data" / "runs.json").read_text(encoding="utf-8"))
            self.assertEqual([r["id"] for r in static_runs], [1, 2])
            self.assertEqual(static_runs[0]["started_at"], "2026-12-24T09:20:00+00:00")
            self.assertNotIn("params_json", static_runs[0])

            errs = json.loads((docs / "data" / "run_errors.json").read_text(encoding="utf-8"))
            self.assertEqual(errs["run_id"], 1)
            self.assertEqual(len(errs["errors"]), 1)

            meta_out = json.loads((docs / "data" / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta_out["latest_trade_date"], "2026-12-24")
            self.assertEqual(meta_out["latest_run"]["id"], 1)
            self.assertEqual(meta_out["latest_run"]["status"], "partial")

            kfile = docs / "data" / "kline" / "HK.01851.json"
            self.assertTrue(kfile.exists())
            kdata = json.loads(kfile.read_text(encoding="utf-8"))
            self.assertEqual(kdata["rows"], 2)
            self.assertEqual(kdata["data"][0][0], "2026-12-23")
            self.assertEqual(len(kdata["data"][0]), 6)
            self.assertFalse((docs / "data" / "kline" / "HK.99999.json").exists())
            self.assertFalse((docs / "data" / "kline" / "HK.01379.json").exists())
            self.assertFalse((docs / "data" / "kline" / "HK.88888.json").exists())


class TestExportKlineTrim(unittest.TestCase):
    def test_max_bars_keeps_latest(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cache = root / "cache"
            cache.mkdir()
            n = 8
            df = pd.DataFrame(
                [
                    {
                        "code": "HK.00001",
                        "name": "測試",
                        "time_key": f"2026-12-{i + 1:02d} 00:00:00",
                        "open": 1.0 + i,
                        "close": 1.1 + i,
                        "high": 1.2 + i,
                        "low": 0.9 + i,
                        "volume": 1000.0 + i,
                        "turnover": 1050.0,
                        "change_rate": 1.0,
                        "date": f"2026-12-{i + 1:02d}",
                        "amount": 1050.0,
                        "amplitude": 3.0,
                        "change": 0.1,
                        "source": "tencent_sina_qfq",
                    }
                    for i in range(n)
                ]
            )
            df.to_csv(cache / "HK_00001_3y.csv", index=False, encoding="utf-8-sig")
            res = export_static.export_klines(root / "docs", ["HK.00001"], cache, max_bars=3)
            self.assertEqual(res["written"], 1)
            data = json.loads((root / "docs" / "data" / "kline" / "HK.00001.json").read_text(encoding="utf-8"))
            self.assertEqual(data["rows"], 3)
            self.assertEqual([r[0] for r in data["data"]], ["2026-12-06", "2026-12-07", "2026-12-08"])
            self.assertEqual(data["data"][-1][4], 8.1)


if __name__ == "__main__":
    unittest.main()
