# -*- coding: utf-8 -*-
"""規則引擎基礎：規則介面、參數定義／解析、股票 context、結果物件。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ParamDef:
    name: str
    label: str
    type: str = "float"  # float | int | str | bool
    default: Any = None
    unit: str = ""  # hkd | pct | ratio | days | text | list
    min_value: float | None = None
    max_value: float | None = None
    description: str = ""


@dataclass
class RuleResult:
    passed: bool
    reason: str
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass
class StockContext:
    """一隻股票喺某一輪掃描嘅資料上下文。"""

    code: str
    name: str = ""
    snapshot: dict[str, Any] = field(default_factory=dict)
    kline: Any = None  # pandas.DataFrame | None
    last_trade_date: str = ""
    market_cap_hkd: float | None = None
    last_price: float | None = None
    turnover_hkd: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class Rule:
    """所有條件類型嘅基類。新增條件 = 繼承 Rule 並 register。"""

    type: str = ""
    label: str = ""
    description: str = ""
    requires: tuple[str, ...] = ("snapshot",)  # "snapshot" / "kline"
    params: tuple[ParamDef, ...] = ()

    def evaluate(self, ctx: StockContext, params: dict[str, Any]) -> RuleResult:  # pragma: no cover - overridden
        raise NotImplementedError


# ---------------------------------------------------------------------------
# 參數解析（Excel 友善：支援 15%、3億、500萬、千分位、Y/N）
# ---------------------------------------------------------------------------
_TRUE = {"1", "true", "yes", "y", "on", "是", "開", "启用", "啟用"}
_FALSE = {"0", "false", "no", "n", "off", "否", "關", "停用", ""}


def parse_bool(raw: Any, default: bool = False) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return bool(raw)
    if raw is None:
        return default
    s = str(raw).strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    raise ValueError(f"無法辨識係／否：{raw!r}（請用 Y 或 N）")


def parse_param_value(pdef: ParamDef, raw: Any) -> Any:
    typ = pdef.type
    unit = pdef.unit
    if typ == "bool":
        return parse_bool(raw, bool(pdef.default))
    if typ == "str":
        if raw is None:
            return str(pdef.default or "")
        return str(raw).strip()
    # 數值類
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        return pdef.default
    if isinstance(raw, bool):
        raise ValueError("需要數字")
    if isinstance(raw, (int, float)):
        num = float(raw)
        if unit == "pct" and abs(num) > 1:
            num = num / 100.0
    else:
        s = str(raw).strip().replace(",", "").replace("，", "").replace(" ", "")
        s = s.replace("HK$", "").replace("HKD", "").replace("hkd", "").replace("港元", "")
        if unit == "pct":
            if s.endswith("%") or s.endswith("％"):
                num = float(s[:-1]) / 100.0
            else:
                num = float(s)
                if abs(num) > 1:
                    num = num / 100.0
        elif unit == "hkd":
            mult = 1.0
            if s.endswith(("億", "亿")):
                mult = 1e8
                s = s[:-1]
            elif s.endswith(("萬", "万")):
                mult = 1e4
                s = s[:-1]
            num = float(s) * mult
        elif unit == "ratio":
            if s.lower().endswith("x") or s.endswith("倍"):
                s = s[:-1]
            num = float(s)
        elif unit == "days":
            if s.endswith(("日", "天")):
                s = s[:-1]
            num = float(s)
        else:
            num = float(s)
    if typ == "int":
        iv = int(round(num))
        if abs(num - iv) > 1e-9:
            raise ValueError(f"需要整數（收到 {num}）")
        val: Any = iv
    else:
        val = num
    if isinstance(val, (int, float)):
        if pdef.min_value is not None and val < pdef.min_value:
            raise ValueError(f"不可小於 {pdef.min_value:g}")
        if pdef.max_value is not None and val > pdef.max_value:
            raise ValueError(f"不可大於 {pdef.max_value:g}")
    return val


def parse_params_text(text: Any) -> dict[str, str]:
    """把 'key=value; key=value'（亦接受全形分號／換行）拆成 dict。"""
    out: dict[str, str] = {}
    if text is None:
        return out
    s = str(text).strip()
    if not s:
        return out
    s = s.replace("；", ";").replace("\r", "\n").replace("\n", ";")
    for part in s.split(";"):
        part = part.strip().replace("＝", "=")
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"參數格式應為 key=value：{part!r}")
        k, v = part.split("=", 1)
        k = k.strip()
        v = v.strip()
        if not k:
            raise ValueError(f"參數缺少名稱：{part!r}")
        out[k] = v
    return out


def resolve_params(rule: Rule, raw_params: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """由規則預設值 + 傳入參數，解析成最終參數 dict；回傳 (params, errors)。"""
    allowed = {p.name: p for p in rule.params}
    resolved: dict[str, Any] = {p.name: p.default for p in rule.params}
    errors: list[str] = []
    for k, raw in (raw_params or {}).items():
        pdef = allowed.get(k)
        if not pdef:
            avail = ", ".join(allowed.keys()) or "（無）"
            errors.append(f"未知參數 {k!r}（{rule.type} 可用參數：{avail}）")
            continue
        try:
            resolved[k] = parse_param_value(pdef, raw)
        except Exception as exc:
            errors.append(f"參數 {k} 無效：{exc}")
    return resolved, errors


def format_param_value(pdef: ParamDef, value: Any) -> str:
    if value is None:
        return ""
    if pdef.type == "bool":
        return "Y" if value else "N"
    if pdef.type == "int":
        return str(int(value))
    if pdef.type == "str":
        return str(value)
    try:
        f = float(value)
    except Exception:
        return str(value)
    if pdef.unit == "pct":
        return f"{f * 100:g}%"
    if pdef.unit == "hkd":
        if f == 0:
            return "0"
        if abs(f) >= 1e8 and abs(f) % 1e6 == 0:
            return f"{f / 1e8:g}億"
        if abs(f) >= 1e4 and abs(f) % 100 == 0:
            return f"{f / 1e4:g}萬"
        return f"{f:g}"
    return f"{f:g}"


def format_params_text(rule: Rule, params: dict[str, Any]) -> str:
    parts = []
    for pdef in rule.params:
        val = params.get(pdef.name, pdef.default)
        parts.append(f"{pdef.name}={format_param_value(pdef, val)}")
    return "; ".join(parts)
