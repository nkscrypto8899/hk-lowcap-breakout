# -*- coding: utf-8 -*-
"""可擴展規則引擎：規則註冊表 + 策略評估 + Excel 設定。"""
from __future__ import annotations

from typing import Any

from .base import (
    ParamDef,
    Rule,
    RuleResult,
    StockContext,
    format_param_value,
    format_params_text,
    parse_bool,
    parse_param_value,
    parse_params_text,
    resolve_params,
)

_REGISTRY: dict[str, Rule] = {}


def register(rule: Rule) -> Rule:
    if not rule.type:
        raise ValueError("Rule.type 不可為空")
    _REGISTRY[rule.type] = rule
    return rule


def get_rule(rule_type: str) -> Rule | None:
    return _REGISTRY.get(rule_type)


def all_rules() -> list[Rule]:
    return list(_REGISTRY.values())


def rule_types_payload() -> list[dict[str, Any]]:
    out = []
    for rule in all_rules():
        out.append(
            {
                "type": rule.type,
                "label": rule.label,
                "description": rule.description,
                "requires": list(rule.requires),
                "params": [
                    {
                        "name": p.name,
                        "label": p.label,
                        "type": p.type,
                        "default": p.default,
                        "unit": p.unit,
                        "min": p.min_value,
                        "max": p.max_value,
                        "description": p.description,
                    }
                    for p in rule.params
                ],
                "example": format_params_text(
                    rule, {p.name: p.default for p in rule.params}
                ),
            }
        )
    return out


# 載入內置規則（builtins 會呼叫 register）
from . import builtins as _builtins  # noqa: E402,F401
