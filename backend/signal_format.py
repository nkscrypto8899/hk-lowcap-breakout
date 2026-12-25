# -*- coding: utf-8 -*-
"""訊號列格式化工具：把 DB signals row 轉成 Telegram／靜態 Dashboard 共用嘅精簡結構。"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

_VOL_RE = re.compile(
    r"(?P<month>\d{4}-\d{2}) 撇除最低 (?P<dropped>\d+) 日後 "
    r"(?P<stable>\d+)/(?P<remaining>\d+) 日成交穩定"
    r"（(?P<ratio>[\d.]+)%，例外 (?P<outliers>\d+) 日；中位換手率 (?P<median>[\d.]+)%）"
)
_AVG_RE = re.compile(r"(?P<month>\d{4}-\d{2}) 平均每日換手率 (?P<avg>[\d.]+)%")


def signal_key(sig: dict[str, Any]) -> str:
    return f"{sig.get('strategy_id') or ''}|{sig.get('code') or ''}|{sig.get('signal_date') or ''}"


def _safe_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except Exception:
        return {}


def _extract_volume_details(reason: dict[str, Any], metrics: dict[str, Any]) -> dict[str, Any] | None:
    months = metrics.get("months") if isinstance(metrics.get("months"), list) else []
    conds = reason.get("conditions") if isinstance(reason.get("conditions"), list) else []
    vol_metrics: dict[str, Any] | None = None
    avg_metrics: dict[str, Any] | None = None
    for cond in conds:
        if not isinstance(cond, dict):
            continue
        rt = cond.get("rule_type")
        cm = cond.get("metrics") if isinstance(cond.get("metrics"), dict) else {}
        if rt == "volume_stability" and (cm.get("months") or cm.get("overall_stable_ratio") is not None):
            vol_metrics = cm
        elif rt == "avg_turnover" and (cm.get("months") or cm.get("months_checked")):
            avg_metrics = cm

    month_detail: dict[str, Any] = {}
    avg_detail: dict[str, Any] = {}
    if vol_metrics:
        vmonths = vol_metrics.get("months") or []
        if vmonths and isinstance(vmonths[-1], dict):
            month_detail = dict(vmonths[-1])
    if avg_metrics:
        amonths = avg_metrics.get("months") or []
        if amonths and isinstance(amonths[-1], dict):
            avg_detail = dict(amonths[-1])

    # 舊訊號（未存 condition metrics）由摘要文字解析
    summary = str(reason.get("summary") or "")
    if not month_detail:
        matches = list(_VOL_RE.finditer(summary))
        if matches:
            m = matches[-1]
            month_detail = {
                "month": m.group("month"),
                "dropped_days": int(m.group("dropped")),
                "stable_days": int(m.group("stable")),
                "remaining_days": int(m.group("remaining")),
                "stable_ratio": float(m.group("ratio")) / 100.0,
                "outlier_days": int(m.group("outliers")),
                "median_turnover": float(m.group("median")) / 100.0,
            }
    if not avg_detail:
        matches = list(_AVG_RE.finditer(summary))
        if matches:
            m = matches[-1]
            avg_detail = {
                "month": m.group("month"),
                "avg_turnover": float(m.group("avg")) / 100.0,
            }
    if not month_detail:
        if not months or not isinstance(months[-1], dict):
            return None
        month_detail = dict(months[-1])

    detail: dict[str, Any] = {
        "kind": "volume_stable",
        "month": month_detail.get("month") or avg_detail.get("month") or "",
        "months_checked": metrics.get("months_checked") or (vol_metrics or {}).get("months_checked"),
        "stable_days": month_detail.get("stable_days"),
        "remaining_days": month_detail.get("remaining_days"),
        "stable_ratio": month_detail.get("stable_ratio"),
        "outlier_days": month_detail.get("outlier_days"),
        "median_turnover": month_detail.get("median_turnover"),
        "avg_turnover": avg_detail.get("avg_turnover"),
        "avg_days": avg_detail.get("days"),
    }
    return detail


def format_signal_row(row: dict[str, Any], strategy_names: dict[str, str] | None = None) -> dict[str, Any]:
    """把 DB signals row 轉成公開／通知用精簡 dict。"""
    reason = _safe_json(row.get("reason_json"))
    metrics = _safe_json(row.get("metrics_json"))
    if not metrics:
        # 兼容新 reason_json 直接含 metrics 頂層欄位
        metrics = {k: v for k, v in reason.items() if k not in ("summary", "conditions", "strategy_id", "strategy_name", "matched_group")}

    strategy_id = str(row.get("strategy_id") or "breakout")
    names = strategy_names or {}
    strategy_name = names.get(strategy_id) or reason.get("strategy_name") or strategy_id
    summary = str(reason.get("summary") or "")

    close_price = row.get("close_price")
    if close_price is None:
        close_price = metrics.get("close") or metrics.get("last_price")
    market_cap = row.get("market_cap_hkd")
    if market_cap is None:
        market_cap = metrics.get("market_cap_hkd")

    metric_main = ""
    metric_sub = ""
    details: dict[str, Any] = {}
    if strategy_id == "volume_stable":
        det = _extract_volume_details(reason, metrics)
        if det:
            details = det
            sd, rd, ratio = det.get("stable_days"), det.get("remaining_days"), det.get("stable_ratio")
            if sd is not None and rd is not None and ratio is not None:
                metric_main = f"穩定 {sd}/{rd}（{float(ratio) * 100:.1f}%）"
            parts: list[str] = []
            if det.get("avg_turnover") is not None:
                parts.append(f"平均換手 {float(det['avg_turnover']) * 100:.3f}%")
            if det.get("outlier_days") is not None:
                parts.append(f"例外 {int(det['outlier_days'])} 日")
            if det.get("median_turnover") is not None:
                parts.append(f"中位換手 {float(det['median_turnover']) * 100:.3f}%")
            metric_sub = "・".join(parts)
            if not metric_main:
                metric_main = "成交量穩定"
    elif strategy_id == "breakout":
        bp = metrics.get("breakout_pct")
        vr = metrics.get("volume_ratio")
        rp = metrics.get("range_pct")
        if bp is not None:
            try:
                metric_main = f"突破 +{float(bp) * 100:.1f}%"
            except Exception:
                metric_main = ""
        parts = []
        if vr is not None:
            try:
                parts.append(f"量比 {float(vr):.2f}x")
            except Exception:
                pass
        if rp is not None:
            try:
                parts.append(f"振幅 {float(rp) * 100:.1f}%")
            except Exception:
                pass
        metric_sub = "・".join(parts)
        details = {
            "kind": "breakout",
            "breakout_pct": bp,
            "volume_ratio": vr,
            "range_pct": rp,
            "consolidation_days": metrics.get("consolidation_days"),
            "range_high": metrics.get("range_high"),
            "range_low": metrics.get("range_low"),
            "volume": metrics.get("volume"),
            "avg_volume": metrics.get("avg_volume"),
        }
    else:
        metric_main = (summary[:48] + "…") if len(summary) > 48 else summary

    return {
        "id": row.get("id"),
        "run_id": row.get("run_id"),
        "strategy_id": strategy_id,
        "strategy_name": strategy_name,
        "code": row.get("code") or "",
        "name": row.get("name") or "",
        "signal_date": str(row.get("signal_date") or "")[:10],
        "market_cap_hkd": market_cap,
        "close_price": close_price,
        "reason_summary": summary,
        "metric_main": metric_main,
        "metric_sub": metric_sub,
        "details": details,
    }


def merge_signal_history(
    history: list[dict[str, Any]],
    new_items: list[dict[str, Any]],
    keep_days: int = 365,
    as_of: str | None = None,
) -> list[dict[str, Any]]:
    """按 key 合併訊號歷史（新資料覆蓋舊），保留最近 keep_days 個曆日。"""
    merged: dict[str, dict[str, Any]] = {}
    for item in history or []:
        if isinstance(item, dict) and item.get("code") and item.get("signal_date"):
            merged[signal_key(item)] = item
    for item in new_items or []:
        if isinstance(item, dict) and item.get("code") and item.get("signal_date"):
            merged[signal_key(item)] = item
    items = list(merged.values())
    if items:
        anchor_txt = as_of or max(str(x.get("signal_date") or "") for x in items)
        try:
            anchor = datetime.strptime(anchor_txt[:10], "%Y-%m-%d").date()
            cutoff = (anchor - timedelta(days=max(1, int(keep_days)))).isoformat()
            items = [x for x in items if str(x.get("signal_date") or "") >= cutoff]
        except Exception:
            pass
    items.sort(key=lambda x: (str(x.get("signal_date") or ""), str(x.get("strategy_id") or ""), str(x.get("code") or "")), reverse=True)
    return items
