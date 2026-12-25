from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pandas as pd

from config import Settings


@dataclass
class SignalResult:
    triggered: bool
    reason: str
    metrics: dict[str, Any]


def _col(df: pd.DataFrame, *names: str) -> pd.Series | None:
    for n in names:
        if n in df.columns:
            return pd.to_numeric(df[n], errors="coerce")
    return None


def analyze_breakout(df: pd.DataFrame, settings: Settings) -> SignalResult:
    """
    MVC pattern: consolidation window -> breakout upward with volume.
    Expects at least consolidation_days + volume_lookback_days rows.
    """
    if df is None or df.empty:
        return SignalResult(False, "無 K 線資料", {})

    close = _col(df, "close")
    high = _col(df, "high")
    low = _col(df, "low")
    vol = _col(df, "volume", "trade_vol", "turnover", "trade_val")
    if close is None or high is None or low is None or vol is None:
        return SignalResult(False, "K 線缺少 OHLCV 欄位", {"columns": list(df.columns)})

    n = settings.consolidation_days
    vb = settings.volume_lookback_days
    if len(df) < max(n, vb) + 1:
        return SignalResult(False, "歷史日線不足", {"rows": len(df), "need": max(n, vb) + 1})

    close = close.reset_index(drop=True)
    high = high.reset_index(drop=True)
    low = low.reset_index(drop=True)
    vol = vol.reset_index(drop=True)

    cons_high = float(high.iloc[-n - 1 : -1].max())
    cons_low = float(low.iloc[-n - 1 : -1].min())
    if not (cons_low > 0 and math_isfinite(cons_high) and math_isfinite(cons_low)):
        return SignalResult(False, "區間價格無效", {})

    range_pct = (cons_high - cons_low) / cons_low
    latest_close = float(close.iloc[-1])
    latest_vol = float(vol.iloc[-1])
    avg_vol = float(vol.iloc[-vb - 1 : -1].mean())
    breakout_level = cons_high * (1 + settings.breakout_buffer_pct)

    metrics: dict[str, Any] = {
        "consolidation_days": n,
        "range_high": cons_high,
        "range_low": cons_low,
        "range_pct": range_pct,
        "breakout_level": breakout_level,
        "breakout_pct": (latest_close - cons_high) / cons_high if cons_high else None,
        "close": latest_close,
        "volume": latest_vol,
        "avg_volume": avg_vol,
        "volume_ratio": (latest_vol / avg_vol) if avg_vol > 0 else None,
        "volume_multiplier_required": settings.volume_multiplier,
    }

    if range_pct > settings.range_pct_max:
        return SignalResult(False, f"橫行振幅過大 {range_pct:.1%} > {settings.range_pct_max:.1%}", metrics)

    if latest_close <= breakout_level:
        return SignalResult(False, f"未突破區間上沿（需 > {breakout_level:.3f}）", metrics)

    if avg_vol <= 0 or latest_vol < settings.volume_multiplier * avg_vol:
        ratio = metrics["volume_ratio"]
        return SignalResult(False, f"成交量不足（量比 {ratio:.2f}x）" if ratio is not None else "成交量不足", metrics)

    return SignalResult(True, "橫行盤整後放量向上突破", metrics)


def math_isfinite(v: float) -> bool:
    import math

    return math.isfinite(v)
