# -*- coding: utf-8 -*-
"""內置條件類型。新增條件：寫一個 Rule 子類別 + register(...) 即可。"""
from __future__ import annotations

import math
from types import SimpleNamespace
from typing import Any

import pandas as pd

from signals import analyze_breakout

from . import register
from .base import ParamDef, Rule, RuleResult, StockContext


def _fmt_hkd(v: float | None) -> str:
    if v is None or not math.isfinite(float(v)):
        return "-"
    n = float(v)
    if abs(n) >= 1e8:
        return f"{n / 1e8:.2f}億"
    if abs(n) >= 1e4:
        return f"{n / 1e4:.1f}萬"
    return f"{n:,.0f}"


def _fmt_pct(v: float | None) -> str:
    if v is None or not math.isfinite(float(v)):
        return "-"
    return f"{float(v) * 100:.1f}%"


def _fmt_pct3(v: float | None) -> str:
    if v is None or not math.isfinite(float(v)):
        return "-"
    return f"{float(v) * 100:.3f}%"


def _col(df: pd.DataFrame, *names: str) -> pd.Series | None:
    for n in names:
        if n in df.columns:
            return pd.to_numeric(df[n], errors="coerce")
    return None


class MarketCapRule(Rule):
    type = "market_cap"
    label = "市值範圍"
    description = "以行情快照的總市值（HKD）篩選；max=0 表示不設上限。"
    requires = ("snapshot",)
    params = (
        ParamDef("min", "市值下限", "float", 0.0, "hkd", 0, None, "HKD"),
        ParamDef("max", "市值上限", "float", 300_000_000.0, "hkd", 0, None, "HKD；0=不限"),
    )

    def evaluate(self, ctx: StockContext, params: dict[str, Any]) -> RuleResult:
        cap = ctx.market_cap_hkd
        metrics = {"market_cap_hkd": cap}
        if cap is None or not math.isfinite(float(cap)) or float(cap) <= 0:
            return RuleResult(False, "無市值資料", metrics)
        cap = float(cap)
        lo = float(params["min"])
        hi = float(params["max"])
        if cap < lo or (hi > 0 and cap > hi):
            rng = f"{_fmt_hkd(lo)} – {'不限' if hi <= 0 else _fmt_hkd(hi)}"
            return RuleResult(False, f"市值 {_fmt_hkd(cap)} 不在 {rng} 範圍", metrics)
        rng = f"{_fmt_hkd(lo)} – {'不限' if hi <= 0 else _fmt_hkd(hi)}"
        return RuleResult(True, f"市值 {_fmt_hkd(cap)} 符合 {rng}", metrics)


class PriceRangeRule(Rule):
    type = "price_range"
    label = "股價範圍"
    description = "以行情快照現價（HKD）篩選；max=0 表示不設上限。"
    requires = ("snapshot",)
    params = (
        ParamDef("min", "股價下限", "float", 0.0, "hkd", 0, None, "HKD"),
        ParamDef("max", "股價上限", "float", 0.0, "hkd", 0, None, "HKD；0=不限"),
    )

    def evaluate(self, ctx: StockContext, params: dict[str, Any]) -> RuleResult:
        price = ctx.last_price
        metrics = {"last_price": price}
        if price is None or not math.isfinite(float(price)) or float(price) <= 0:
            return RuleResult(False, "無有效股價", metrics)
        price = float(price)
        lo = float(params["min"])
        hi = float(params["max"])
        if price < lo or (hi > 0 and price > hi):
            rng = f"{lo:g} – {'不限' if hi <= 0 else f'{hi:g}'} HKD"
            return RuleResult(False, f"股價 {price:g} 不在 {rng} 範圍", metrics)
        return RuleResult(True, f"股價 {price:g} HKD 符合範圍", metrics)


class TurnoverMinRule(Rule):
    type = "turnover_min"
    label = "最低成交額"
    description = "以行情快照當日成交額（HKD）篩選；min=0 表示不限。"
    requires = ("snapshot",)
    params = (
        ParamDef("min", "最低成交額", "float", 0.0, "hkd", 0, None, "HKD；0=不限"),
    )

    def evaluate(self, ctx: StockContext, params: dict[str, Any]) -> RuleResult:
        turnover = ctx.turnover_hkd if ctx.turnover_hkd is not None else 0.0
        mn = float(params["min"])
        metrics = {"turnover_hkd": turnover}
        if mn <= 0:
            return RuleResult(True, "成交額不限", metrics)
        if not math.isfinite(float(turnover)) or float(turnover) < mn:
            return RuleResult(False, f"成交額 {_fmt_hkd(turnover)} < 最低 {_fmt_hkd(mn)}", metrics)
        return RuleResult(True, f"成交額 {_fmt_hkd(turnover)} ≥ {_fmt_hkd(mn)}", metrics)


class BreakoutRule(Rule):
    type = "breakout"
    label = "橫行盤整 + 放量突破"
    description = "過去 N 日高低區間振幅受限，最新收市價突破區間上沿，且成交量高於平均倍數。"
    requires = ("kline",)
    params = (
        ParamDef("consolidation_days", "盤整窗口", "int", 20, "days", 2, 500, "日"),
        ParamDef("range_pct_max", "區間振幅上限", "float", 0.15, "pct", 0, None, "例 15%"),
        ParamDef("breakout_buffer_pct", "突破緩衝", "float", 0.01, "pct", 0, None, "例 1%"),
        ParamDef("volume_lookback_days", "成交量對比天數", "int", 20, "days", 2, 500, "日"),
        ParamDef("volume_multiplier", "成交量倍數", "float", 2.0, "ratio", 0, None, "例 2.0"),
    )

    def evaluate(self, ctx: StockContext, params: dict[str, Any]) -> RuleResult:
        df = ctx.kline
        if df is None or getattr(df, "empty", True):
            return RuleResult(False, "無 K 線資料", {})
        ns = SimpleNamespace(
            consolidation_days=int(params["consolidation_days"]),
            range_pct_max=float(params["range_pct_max"]),
            breakout_buffer_pct=float(params["breakout_buffer_pct"]),
            volume_lookback_days=int(params["volume_lookback_days"]),
            volume_multiplier=float(params["volume_multiplier"]),
        )
        res = analyze_breakout(df, ns)  # type: ignore[arg-type]
        return RuleResult(bool(res.triggered), res.reason, dict(res.metrics or {}))


class MomentumRule(Rule):
    type = "momentum"
    label = "N 日升跌幅"
    description = "最新收市價相對 N 個交易日前收市價的升跌幅；max_pct=0 表示不設上限。"
    requires = ("kline",)
    params = (
        ParamDef("days", "回看交易日", "int", 20, "days", 2, 1000, "日"),
        ParamDef("min_pct", "最小升跌幅", "float", 0.10, "pct", None, None, "例 10%"),
        ParamDef("max_pct", "最大升跌幅", "float", 0.0, "pct", None, None, "0=不限"),
    )

    def evaluate(self, ctx: StockContext, params: dict[str, Any]) -> RuleResult:
        df = ctx.kline
        if df is None or getattr(df, "empty", True):
            return RuleResult(False, "無 K 線資料", {})
        close = _col(df, "close")
        if close is None:
            return RuleResult(False, "K 線缺少 close 欄位", {})
        close = close.dropna().reset_index(drop=True)
        days = int(params["days"])
        if len(close) < days + 1:
            return RuleResult(False, "歷史日線不足", {"rows": len(close), "need": days + 1})
        start = float(close.iloc[-days - 1])
        end = float(close.iloc[-1])
        if not (start > 0 and math.isfinite(start) and math.isfinite(end)):
            return RuleResult(False, "價格無效", {})
        ret = (end - start) / start
        mn = float(params["min_pct"])
        mx = float(params["max_pct"])
        metrics = {"return_pct": ret, "days": days, "start_close": start, "end_close": end}
        if ret < mn or (mx != 0 and ret > mx):
            rng = f"{_fmt_pct(mn)} 至 {'不限' if mx == 0 else _fmt_pct(mx)}"
            return RuleResult(False, f"{days} 日升跌 {_fmt_pct(ret)} 不在 {rng}", metrics)
        return RuleResult(True, f"{days} 日升跌 {_fmt_pct(ret)} 符合", metrics)


class VolumeSpikeRule(Rule):
    type = "volume_spike"
    label = "成交量倍數（量比）"
    description = "最新一日成交量相對之前 N 日平均成交量的倍數；max_ratio=0 表示不設上限。"
    requires = ("kline",)
    params = (
        ParamDef("lookback_days", "對比天數", "int", 20, "days", 2, 1000, "日"),
        ParamDef("min_ratio", "最小倍數", "float", 2.0, "ratio", 0, None, "例 2.0"),
        ParamDef("max_ratio", "最大倍數", "float", 0.0, "ratio", 0, None, "0=不限"),
    )

    def evaluate(self, ctx: StockContext, params: dict[str, Any]) -> RuleResult:
        df = ctx.kline
        if df is None or getattr(df, "empty", True):
            return RuleResult(False, "無 K 線資料", {})
        vol = _col(df, "volume", "trade_vol")
        if vol is None:
            return RuleResult(False, "K 線缺少 volume 欄位", {})
        vol = vol.reset_index(drop=True)
        lb = int(params["lookback_days"])
        if len(vol) < lb + 1:
            return RuleResult(False, "歷史日線不足", {"rows": len(vol), "need": lb + 1})
        latest = float(vol.iloc[-1])
        avg = float(vol.iloc[-lb - 1 : -1].mean())
        metrics = {"volume": latest, "avg_volume": avg, "lookback_days": lb}
        if not (avg > 0 and math.isfinite(avg)):
            return RuleResult(False, "平均成交量無效", metrics)
        ratio = latest / avg
        mn = float(params["min_ratio"])
        mx = float(params["max_ratio"])
        metrics["volume_ratio"] = ratio
        if ratio < mn or (mx > 0 and ratio > mx):
            rng = f"≥ {mn:g}x" if mx <= 0 else f"{mn:g}x – {mx:g}x"
            return RuleResult(False, f"量比 {ratio:.2f}x 不符合 {rng}", metrics)
        return RuleResult(True, f"量比 {ratio:.2f}x 符合", metrics)


def _resolve_shares(ctx: StockContext) -> float | None:
    """已發行總股本：優先 snapshot.total_shares，其次 h_shares，最後 market_cap / last_price。"""
    snap = ctx.snapshot or {}
    for key in ("total_shares", "h_shares"):
        try:
            v = float(snap.get(key))
            if math.isfinite(v) and v > 0:
                return v
        except Exception:
            pass
    if ctx.market_cap_hkd and ctx.last_price and ctx.last_price > 0:
        return float(ctx.market_cap_hkd) / float(ctx.last_price)
    return None


def _volume_work(ctx: StockContext):
    """整理日期＋成交量，回傳 (work_df, shares, error)。work_df 有 _y/_m/_ratio 欄。"""
    df = ctx.kline
    if df is None or getattr(df, "empty", True):
        return None, None, "無 K 線資料"
    vol = _col(df, "volume", "trade_vol")
    if vol is None:
        return None, None, "K 線缺少 volume 欄位"
    if "date" in df.columns:
        dts = pd.to_datetime(df["date"], errors="coerce")
    elif "time_key" in df.columns:
        dts = pd.to_datetime(df["time_key"], errors="coerce")
    else:
        return None, None, "K 線缺少日期欄位"
    work = pd.DataFrame({"dt": dts, "volume": vol}).dropna(subset=["dt"])
    work = work[work["volume"].notna()].sort_values("dt").reset_index(drop=True)
    if work.empty:
        return None, None, "沒有有效成交量資料"
    shares = _resolve_shares(ctx)
    if not shares or shares <= 0:
        return None, None, "無總股本資料（無法計算換手率）"
    work["_y"] = work["dt"].dt.year
    work["_m"] = work["dt"].dt.month
    work["_ratio"] = work["volume"].astype(float) / shares
    return work, shares, None


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    idx = year * 12 + (month - 1) + delta
    return idx // 12, idx % 12 + 1


def _target_months(work: pd.DataFrame, n_months: int, include_current: bool) -> list[tuple[int, int]]:
    last_date = work["dt"].iloc[-1].date()
    end_y, end_m = last_date.year, last_date.month
    if not include_current:
        end_y, end_m = _shift_month(end_y, end_m, -1)
    return [_shift_month(end_y, end_m, -i) for i in range(n_months - 1, -1, -1)]


class VolumeStabilityRule(Rule):
    type = "volume_stability"
    label = "成交量穩定（每日成交量水平）"
    description = (
        "過去 N 個曆月，每月先撇除成交量最低的指定日數，再檢查剩餘交易日中有幾多日的成交量"
        "維持在中位數 ±偏差% 之內；穩定日比例及例外日數需符合門檻。"
    )
    requires = ("snapshot", "kline")
    params = (
        ParamDef("lookback_months", "回看月數", "int", 1, "months", 1, 60, "N 個曆月（預設 1）"),
        ParamDef("include_current_month", "包括當月至今", "bool", False, "bool", None, None, "N=只用最近 N 個完整曆月；Y=包括最後交易日所屬月份（截至最新）"),
        ParamDef("drop_lowest_days", "撇除最低成交量日數", "int", 2, "days", 0, 22, "每月先剔除成交量最低 N 日再觀察（預設 2，可改 3）"),
        ParamDef("deviation_pct", "成交量水平偏差", "float", 0.30, "pct", 0, None, "每日成交量在中位數 ±X% 內視為穩定（預設 30%）"),
        ParamDef("min_stable_ratio", "最少穩定日比例", "float", 0.60, "pct", 0, 1, "剩餘交易日中至少幾多比例要穩定（預設 60%）"),
        ParamDef("max_outlier_days", "最多例外日數", "int", 5, "days", 0, 99, "穩定日以外最多容許幾多日（預設 5；設大值如 31 等於不限）"),
        ParamDef("min_days_per_month", "每曆月最少交易日", "int", 10, "days", 0, 31, "少於此日數的月份當不合格（預設 10；0=不要求）"),
    )

    def evaluate(self, ctx: StockContext, params: dict[str, Any]) -> RuleResult:
        work, shares, err = _volume_work(ctx)
        if err:
            return RuleResult(False, err, {})
        n_months = max(1, int(params["lookback_months"]))
        include_current = bool(params["include_current_month"])
        drop_n = max(0, int(params["drop_lowest_days"]))
        dev = float(params["deviation_pct"])
        min_ratio = float(params["min_stable_ratio"])
        max_outliers = int(params["max_outlier_days"])
        min_days = int(params["min_days_per_month"])

        target_months = _target_months(work, n_months, include_current)
        month_stats: list[dict[str, Any]] = []
        failures: list[str] = []
        for (y, m) in target_months:
            label = f"{y:04d}-{m:02d}"
            sub = work[(work["_y"] == y) & (work["_m"] == m)]
            days = int(len(sub))
            stat: dict[str, Any] = {"month": label, "days": days, "passed": False}
            if days == 0:
                stat["failure"] = "沒有交易日資料"
                failures.append(f"{label} 沒有交易日資料")
                month_stats.append(stat)
                continue
            if min_days > 0 and days < min_days:
                stat["failure"] = f"只有 {days} 個交易日 < 最少 {min_days} 日"
                failures.append(f"{label} " + stat["failure"])
                month_stats.append(stat)
                continue
            vols = sorted(float(v) for v in sub["volume"].tolist())
            k = min(drop_n, max(0, days - 1))
            remaining = vols[k:]
            rem_n = len(remaining)
            med = float(pd.Series(remaining).median())
            lo = med * (1 - dev)
            hi = med * (1 + dev)
            stable = sum(1 for v in remaining if lo <= v <= hi)
            outliers = rem_n - stable
            ratio = (stable / rem_n) if rem_n else 0.0
            required = int(math.ceil(min_ratio * rem_n - 1e-9))
            stat.update(
                {
                    "dropped_days": k,
                    "remaining_days": rem_n,
                    "median_volume": med,
                    "median_turnover": med / shares,
                    "band_low_volume": lo,
                    "band_high_volume": hi,
                    "stable_days": stable,
                    "stable_ratio": ratio,
                    "required_stable_days": required,
                    "outlier_days": outliers,
                    "max_outlier_days": max_outliers,
                }
            )
            fail_parts: list[str] = []
            if stable < required:
                fail_parts.append(
                    f"只有 {stable}/{rem_n} 日成交穩定（{ratio * 100:.1f}% < {min_ratio * 100:.1f}%，需要 ≥ {required} 日）"
                )
            if outliers > max_outliers:
                fail_parts.append(f"例外 {outliers} 日 > 最多 {max_outliers} 日")
            if fail_parts:
                stat["failure"] = "；".join(fail_parts)
                failures.append(f"{label} " + stat["failure"])
            else:
                stat["passed"] = True
            month_stats.append(stat)

        overall_stable = sum(int(s.get("stable_days") or 0) for s in month_stats)
        overall_rem = sum(int(s.get("remaining_days") or 0) for s in month_stats)
        metrics: dict[str, Any] = {
            "shares": shares,
            "lookback_months": n_months,
            "include_current_month": include_current,
            "drop_lowest_days": drop_n,
            "deviation_pct": dev,
            "min_stable_ratio": min_ratio,
            "max_outlier_days": max_outliers,
            "min_days_per_month": min_days,
            "months_checked": len(target_months),
            "months_passed": sum(1 for s in month_stats if s.get("passed")),
            "total_days": sum(int(s.get("days") or 0) for s in month_stats),
            "overall_stable_ratio": (overall_stable / overall_rem) if overall_rem else None,
            "months": month_stats,
        }
        if failures:
            shown = "；".join(failures[:3])
            if len(failures) > 3:
                shown += f"（其餘 {len(failures) - 3} 個月同類問題）"
            return RuleResult(False, "未通過：" + shown, metrics)

        label2 = "含當月至今" if include_current else "完整曆月"
        parts = []
        for s in month_stats:
            parts.append(
                f"{s['month']} 撇除最低 {s['dropped_days']} 日後 {s['stable_days']}/{s['remaining_days']} 日成交穩定"
                f"（{s['stable_ratio'] * 100:.1f}%，例外 {s['outlier_days']} 日；中位換手率 {_fmt_pct3(s['median_turnover'])}）"
            )
        reason = f"過去 {n_months} 個{label2}：" + "；".join(parts)
        return RuleResult(True, reason, metrics)


class AvgTurnoverRule(Rule):
    type = "avg_turnover"
    label = "每月平均換手率"
    description = (
        "過去 N 個曆月，每月平均每日換手率 =（該月總成交量 ÷ 該月交易日數）÷ 已發行總股本；"
        "預設要求嚴格 > 下限（0.05%）且不超過上限（0.12%，0=不限）。"
    )
    requires = ("snapshot", "kline")
    params = (
        ParamDef("lookback_months", "回看月數", "int", 1, "months", 1, 60, "N 個曆月（預設 1）"),
        ParamDef("include_current_month", "包括當月至今", "bool", False, "bool", None, None, "N=只用最近 N 個完整曆月；Y=包括最後交易日所屬月份（截至最新）"),
        ParamDef("min_avg_pct", "平均換手率下限", "float", 0.0005, "pct", 0, None, "每月平均每日換手率要嚴格大於此值（預設 0.05%；0=不限）"),
        ParamDef("max_avg_pct", "平均換手率上限", "float", 0.0012, "pct", 0, None, "預設 0.12%（0.1% 高一點也可以）；0=不限"),
        ParamDef("min_days_per_month", "每曆月最少交易日", "int", 10, "days", 0, 31, "少於此日數的月份當不合格（預設 10；0=不要求）"),
    )

    def evaluate(self, ctx: StockContext, params: dict[str, Any]) -> RuleResult:
        work, shares, err = _volume_work(ctx)
        if err:
            return RuleResult(False, err, {})
        n_months = max(1, int(params["lookback_months"]))
        include_current = bool(params["include_current_month"])
        min_avg = float(params["min_avg_pct"])
        max_avg = float(params["max_avg_pct"])
        min_days = int(params["min_days_per_month"])

        target_months = _target_months(work, n_months, include_current)
        month_stats: list[dict[str, Any]] = []
        failures: list[str] = []
        for (y, m) in target_months:
            label = f"{y:04d}-{m:02d}"
            sub = work[(work["_y"] == y) & (work["_m"] == m)]
            days = int(len(sub))
            stat: dict[str, Any] = {"month": label, "days": days, "passed": False}
            if days == 0:
                stat["failure"] = "沒有交易日資料"
                failures.append(f"{label} 沒有交易日資料")
                month_stats.append(stat)
                continue
            total_vol = float(sub["volume"].astype(float).sum())
            avg_daily_vol = total_vol / days
            avg_turn = avg_daily_vol / shares
            stat.update(
                {
                    "total_volume": total_vol,
                    "avg_daily_volume": avg_daily_vol,
                    "avg_turnover": avg_turn,
                }
            )
            fail_parts: list[str] = []
            if min_days > 0 and days < min_days:
                fail_parts.append(f"只有 {days} 個交易日 < 最少 {min_days} 日")
            if min_avg > 0 and not (avg_turn > min_avg):
                fail_parts.append(
                    f"平均每日換手率 {_fmt_pct3(avg_turn)} 未高於 {_fmt_pct3(min_avg)}（需嚴格大於）"
                )
            if max_avg > 0 and avg_turn > max_avg:
                fail_parts.append(
                    f"平均每日換手率 {_fmt_pct3(avg_turn)} > 上限 {_fmt_pct3(max_avg)}"
                )
            if fail_parts:
                stat["failure"] = "；".join(fail_parts)
                failures.append(f"{label} " + stat["failure"])
            else:
                stat["passed"] = True
            month_stats.append(stat)

        metrics: dict[str, Any] = {
            "shares": shares,
            "lookback_months": n_months,
            "include_current_month": include_current,
            "min_avg_pct": min_avg,
            "max_avg_pct": max_avg,
            "min_days_per_month": min_days,
            "months_checked": len(target_months),
            "months_passed": sum(1 for s in month_stats if s.get("passed")),
            "months": month_stats,
        }
        if failures:
            shown = "；".join(failures[:3])
            if len(failures) > 3:
                shown += f"（其餘 {len(failures) - 3} 個月同類問題）"
            return RuleResult(False, "未通過：" + shown, metrics)

        label2 = "含當月至今" if include_current else "完整曆月"
        parts = []
        for s in month_stats:
            rng = []
            if min_avg > 0:
                rng.append(f"> {_fmt_pct3(min_avg)}")
            if max_avg > 0:
                rng.append(f"≤ {_fmt_pct3(max_avg)}")
            parts.append(
                f"{s['month']} 平均每日換手率 {_fmt_pct3(s['avg_turnover'])}"
                f"（{'、'.join(rng) if rng else '不限'}，{s['days']} 個交易日）"
            )
        reason = f"過去 {n_months} 個{label2}：" + "；".join(parts)
        return RuleResult(True, reason, metrics)


register(MarketCapRule())
register(PriceRangeRule())
register(TurnoverMinRule())
register(BreakoutRule())
register(MomentumRule())
register(VolumeSpikeRule())
register(VolumeStabilityRule())
register(AvgTurnoverRule())
