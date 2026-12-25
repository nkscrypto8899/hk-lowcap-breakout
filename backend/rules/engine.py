# -*- coding: utf-8 -*-
"""策略／條件評估引擎：組內 AND、組間 AND/OR，支援 snapshot 預篩。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from . import get_rule
from .base import RuleResult, StockContext


@dataclass
class Condition:
    group_key: str = "A"
    seq: int = 0
    rule_type: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True
    note: str = ""
    row_no: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Strategy:
    id: str
    name: str = ""
    enabled: bool = True
    group_logic: str = "OR"  # 組間邏輯：OR（任何一組通過）／AND（所有組通過）
    cooldown_days: int = 5
    note: str = ""
    conditions: list[Condition] = field(default_factory=list)

    def active_conditions(self) -> list[Condition]:
        return [c for c in self.conditions if c.enabled]

    def ordered_conditions(self) -> list[Condition]:
        return sorted(self.active_conditions(), key=lambda c: (c.seq, c.group_key, c.rule_type))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "enabled": bool(self.enabled),
            "group_logic": self.group_logic,
            "cooldown_days": int(self.cooldown_days),
            "note": self.note,
            "conditions": [c.to_dict() for c in self.conditions],
        }


@dataclass
class ConditionResult:
    group_key: str
    rule_type: str
    label: str
    passed: bool
    reason: str
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass
class StrategyResult:
    strategy_id: str
    strategy_name: str
    passed: bool
    reason: str
    metrics: dict[str, Any] = field(default_factory=dict)
    conditions: list[ConditionResult] = field(default_factory=list)
    matched_group: str | None = None


@dataclass
class PrefilterResult:
    state: str  # dead | need_kline | pass_snapshot
    reason: str = ""


def grouped_conditions(strategy: Strategy) -> dict[str, list[Condition]]:
    groups: dict[str, list[Condition]] = {}
    for cond in strategy.ordered_conditions():
        key = (cond.group_key or "A").strip() or "A"
        groups.setdefault(key, []).append(cond)
    return groups


def _eval_condition(cond: Condition, ctx: StockContext) -> ConditionResult:
    rule = get_rule(cond.rule_type)
    if rule is None:
        return ConditionResult(
            cond.group_key or "A", cond.rule_type, cond.rule_type, False,
            f"未知規則類型 {cond.rule_type!r}", {},
        )
    try:
        res: RuleResult = rule.evaluate(ctx, cond.params)
        if not isinstance(res, RuleResult):
            res = RuleResult(bool(res), str(res), {})
    except Exception as exc:  # 規則出錯不應令全個掃描崩潰
        res = RuleResult(False, f"規則執行失敗：{exc}", {})
    return ConditionResult(
        group_key=cond.group_key or "A",
        rule_type=cond.rule_type,
        label=rule.label,
        passed=bool(res.passed),
        reason=str(res.reason or ""),
        metrics=dict(res.metrics or {}),
    )


def _merge_metrics(target: dict[str, Any], source: dict[str, Any]) -> None:
    for k, v in source.items():
        if k not in target:
            target[k] = v


def evaluate_strategy(strategy: Strategy, ctx: StockContext) -> StrategyResult:
    """完整評估一個策略（需要 kline 的規則會讀 ctx.kline；無 kline 會 fail）。"""
    groups = grouped_conditions(strategy)
    if not groups:
        return StrategyResult(strategy.id, strategy.name, False, "策略沒有啟用條件", {})

    all_results: list[ConditionResult] = []
    group_outcomes: list[tuple[str, bool, list[ConditionResult]]] = []
    for gkey, conds in groups.items():
        results = [_eval_condition(c, ctx) for c in conds]
        all_results.extend(results)
        group_outcomes.append((gkey, all(c.passed for c in results), results))

    logic = (strategy.group_logic or "OR").upper()
    if logic == "AND":
        passed = all(ok for _, ok, _ in group_outcomes)
        matched_groups = [g for g, ok, _ in group_outcomes if ok] if passed else []
    else:
        matched_groups = [g for g, ok, _ in group_outcomes if ok]
        passed = bool(matched_groups)

    metrics: dict[str, Any] = {}
    if passed:
        wanted = set(matched_groups)
        for cond_res in all_results:
            if cond_res.group_key in wanted:
                _merge_metrics(metrics, cond_res.metrics)
        primary = matched_groups[0]
        primary_results = [
            c for g, ok, rs in group_outcomes if g == primary for c in rs if c.passed
        ]
        breakout_reasons = [
            c.reason for c in primary_results if c.rule_type == "breakout" and c.reason
        ]
        if breakout_reasons:
            reason = breakout_reasons[0]
        else:
            reason = "；".join(c.reason for c in primary_results if c.reason) or "符合所有條件"
        matched_group: str | None = primary if logic != "AND" else ",".join(matched_groups)
    else:
        for cond_res in all_results:
            _merge_metrics(metrics, cond_res.metrics)
        failed_reasons = [c.reason for c in all_results if not c.passed and c.reason]
        unique: list[str] = []
        for r in failed_reasons:
            if r not in unique:
                unique.append(r)
        reason = "未通過：" + "；".join(unique) if unique else "未通過"
        matched_group = None

    # 基本欄位（若規則 metrics 未提供）
    if ctx.market_cap_hkd is not None and "market_cap_hkd" not in metrics:
        metrics["market_cap_hkd"] = ctx.market_cap_hkd
    if ctx.last_price is not None and "last_price" not in metrics:
        metrics["last_price"] = ctx.last_price

    return StrategyResult(
        strategy_id=strategy.id,
        strategy_name=strategy.name,
        passed=passed,
        reason=reason,
        metrics=metrics,
        conditions=all_results,
        matched_group=matched_group,
    )


def prefilter_strategy(strategy: Strategy, ctx: StockContext) -> PrefilterResult:
    """只評估 snapshot 規則，判斷需唔需要讀 K 線：
    - dead：已肯定唔會通過，可以跳過
    - pass_snapshot：只用 snapshot 規則已通過（唔需要 K 線）
    - need_kline：需要 K 線再完整評估
    """
    groups = grouped_conditions(strategy)
    if not groups:
        return PrefilterResult("dead", "策略沒有啟用條件")

    group_states: list[tuple[str, str]] = []
    for _, conds in groups.items():
        snap_fail: list[str] = []
        has_kline = False
        for cond in conds:
            rule = get_rule(cond.rule_type)
            if rule is None:
                return PrefilterResult("dead", f"未知規則類型 {cond.rule_type!r}")
            needs_kline = "kline" in rule.requires
            needs_snapshot = "snapshot" in rule.requires
            if needs_kline:
                has_kline = True
            # 只可以用「純 snapshot」規則做預篩；同時需要 kline 嘅規則留待讀完日線再評估
            if needs_snapshot and not needs_kline:
                res = _eval_condition(cond, ctx)
                if not res.passed:
                    snap_fail.append(res.reason)
        if snap_fail:
            dedup = list(dict.fromkeys(r for r in snap_fail if r))
            group_states.append(("dead", "；".join(dedup)))
        elif has_kline:
            group_states.append(("need_kline", ""))
        else:
            group_states.append(("pass", ""))

    logic = (strategy.group_logic or "OR").upper()
    if logic == "AND":
        dead = [r for s, r in group_states if s == "dead"]
        if dead:
            return PrefilterResult("dead", "；".join(dict.fromkeys(r for r in dead if r)))
        if any(s == "need_kline" for s, _ in group_states):
            return PrefilterResult("need_kline")
        return PrefilterResult("pass_snapshot")

    # OR
    if any(s == "pass" for s, _ in group_states):
        return PrefilterResult("pass_snapshot")
    if any(s == "need_kline" for s, _ in group_states):
        return PrefilterResult("need_kline")
    dead = [r for s, r in group_states if s == "dead" and r]
    return PrefilterResult("dead", "；".join(dict.fromkeys(dead)))
