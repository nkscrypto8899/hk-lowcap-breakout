# -*- coding: utf-8 -*-
"""規則服務層：DB ↔ Strategy、data/rules.xlsx 自動匯入／重載、上傳、範本。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import db
from config import RULES_PATH, Settings

from . import config_io, format_params_text, get_rule, rule_types_payload
from .engine import Condition, Strategy


def record_to_strategy(rec: dict[str, Any]) -> Strategy:
    conds = [
        Condition(
            group_key=c.get("group_key") or "A",
            seq=int(c.get("seq", 0) or 0),
            rule_type=c.get("rule_type") or "",
            params=dict(c.get("params") or {}),
            enabled=bool(c.get("enabled", True)),
            note=c.get("note") or "",
            row_no=c.get("row_no"),
        )
        for c in rec.get("conditions", [])
    ]
    return Strategy(
        id=str(rec.get("id") or ""),
        name=rec.get("name") or str(rec.get("id") or ""),
        enabled=bool(rec.get("enabled", True)),
        group_logic=(rec.get("group_logic") or "OR").upper(),
        cooldown_days=int(rec.get("cooldown_days", 5) or 0),
        note=rec.get("note") or "",
        conditions=conds,
    )


def load_strategies() -> list[Strategy]:
    return [record_to_strategy(r) for r in db.list_strategy_records()]


def default_strategy_from_settings(settings: Settings) -> Strategy:
    """把現有 Settings 的掃描條件轉成預設策略（升級時沿用用戶現有數值）。"""
    conds = [
        Condition(
            group_key="A", seq=1, rule_type="market_cap",
            params={"min": float(settings.min_market_cap_hkd), "max": float(settings.max_market_cap_hkd)},
            enabled=True, note="市值範圍",
        ),
        Condition(
            group_key="A", seq=2, rule_type="price_range",
            params={"min": float(settings.min_price_hkd), "max": 0.0},
            enabled=True, note="股價範圍",
        ),
        Condition(
            group_key="A", seq=3, rule_type="turnover_min",
            params={"min": float(settings.min_avg_turnover_hkd)},
            enabled=True, note="最低成交額",
        ),
        Condition(
            group_key="A", seq=4, rule_type="breakout",
            params={
                "consolidation_days": int(settings.consolidation_days),
                "range_pct_max": float(settings.range_pct_max),
                "breakout_buffer_pct": float(settings.breakout_buffer_pct),
                "volume_lookback_days": int(settings.volume_lookback_days),
                "volume_multiplier": float(settings.volume_multiplier),
            },
            enabled=True, note="橫行盤整 + 放量向上突破",
        ),
    ]
    return Strategy(
        id="breakout",
        name="低市值橫行突破",
        enabled=True,
        group_logic="OR",
        cooldown_days=int(settings.cooldown_days),
        note="由原本設定自動遷移（可自行加減條件）",
        conditions=conds,
    )


def _seed_default(settings: Settings | None = None) -> None:
    settings = settings or db.get_settings()
    st = default_strategy_from_settings(settings)
    db.replace_strategies([st.to_dict()])
    db.set_rules_meta(
        source_path="migrated_from_settings",
        file_mtime=None,
        imported_at=db.utc_now_iso(),
        last_error=None,
    )


def _write_workbook_from_db(path: Path) -> None:
    strategies = load_strategies()
    data = config_io.workbook_bytes(strategies)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    mtime = path.stat().st_mtime
    db.set_rules_meta(source_path=str(path), file_mtime=mtime, last_error=None)


def _import_bytes(data: bytes, path: Path, mtime: float) -> dict[str, Any]:
    parsed = config_io.parse_excel_bytes(data, source=str(path))
    now = db.utc_now_iso()
    if not parsed.ok:
        errors = list(parsed.errors) or ["規則檔案無有效策略"]
        err = {
            "errors": errors,
            "warnings": list(parsed.warnings),
            "at": now,
            "source": str(path),
        }
        db.set_rules_meta(file_mtime=mtime, last_error=err)
        return {
            "ok": False,
            "reloaded": False,
            "errors": errors,
            "warnings": list(parsed.warnings),
            "summary": parsed.summary(),
        }
    db.replace_strategies([s.to_dict() for s in parsed.strategies])
    db.set_rules_meta(source_path=str(path), file_mtime=mtime, imported_at=now, last_error=None)
    return {
        "ok": True,
        "reloaded": True,
        "errors": [],
        "warnings": list(parsed.warnings),
        "summary": parsed.summary(),
        "strategies": [s.to_dict() for s in parsed.strategies],
    }


def reload_from_excel(path: Path | str | None = None) -> dict[str, Any]:
    p = Path(path) if path else Path(RULES_PATH)
    if not p.exists():
        return {
            "ok": False,
            "fatal": True,
            "reloaded": False,
            "error": f"找不到規則檔案：{p}",
            "errors": [f"找不到規則檔案：{p}"],
            "warnings": [],
        }
    try:
        data = p.read_bytes()
        mtime = p.stat().st_mtime
    except Exception as exc:
        return {
            "ok": False,
            "fatal": True,
            "reloaded": False,
            "error": f"無法讀取規則檔案：{exc}",
            "errors": [f"無法讀取規則檔案：{exc}"],
            "warnings": [],
        }
    return _import_bytes(data, p, mtime)


def upload_excel_bytes(data: bytes) -> dict[str, Any]:
    """上傳新 rules.xlsx：先驗證，通過才覆寫檔案並套用；有錯唔會覆寫現有檔案／規則。"""
    path = Path(RULES_PATH)
    if not data:
        return {"ok": False, "uploaded": False, "errors": ["檔案是空的"], "warnings": []}
    parsed = config_io.parse_excel_bytes(data, source=str(path))
    if not parsed.ok:
        return {
            "ok": False,
            "uploaded": False,
            "errors": list(parsed.errors) or ["規則檔案無有效策略"],
            "warnings": list(parsed.warnings),
            "summary": parsed.summary(),
        }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, path)
        mtime = path.stat().st_mtime
    except Exception as exc:
        return {
            "ok": False,
            "uploaded": False,
            "errors": [f"儲存檔案失敗：{exc}"],
            "warnings": [],
        }
    res = _import_bytes(data, path, mtime)
    res["uploaded"] = True
    return res


def ensure_rules(settings: Settings | None = None, force_reload: bool = False) -> dict[str, Any]:
    """確保 DB 有策略、Excel 存在，並喺檔案更新時自動匯入。"""
    path = Path(RULES_PATH)
    records = db.list_strategy_records()

    if not records:
        if path.exists():
            res = reload_from_excel(path)
            if res.get("ok"):
                return {**res, "seeded": False}
            # 檔案有錯而 DB 未有規則：先用現有 Settings 建立預設，保留錯誤訊息
            err = res.get("errors") or []
            _seed_default(settings)
            mtime = path.stat().st_mtime if path.exists() else None
            now = db.utc_now_iso()
            db.set_rules_meta(
                source_path=str(path),
                file_mtime=mtime,
                imported_at=db.utc_now_iso(),
                last_error={"errors": err, "warnings": res.get("warnings") or [], "at": now, "source": str(path)},
            )
            return {
                "ok": True,
                "reloaded": False,
                "seeded": True,
                "errors": err,
                "warnings": res.get("warnings") or [],
            }
        _seed_default(settings)
        _write_workbook_from_db(path)
        return {"ok": True, "reloaded": False, "seeded": True, "errors": [], "warnings": []}

    # DB 已有策略
    if not path.exists():
        try:
            _write_workbook_from_db(path)
            return {"ok": True, "reloaded": False, "regenerated_excel": True, "errors": [], "warnings": []}
        except Exception as exc:
            return {"ok": True, "reloaded": False, "errors": [], "warnings": [f"無法產生 rules.xlsx：{exc}"]}

    mtime = path.stat().st_mtime
    meta = db.get_rules_meta()
    old_mtime = meta.get("file_mtime")
    if force_reload or old_mtime is None or abs(float(old_mtime) - mtime) > 1e-3:
        return reload_from_excel(path)
    last_err = meta.get("last_error") or {}
    return {
        "ok": True,
        "reloaded": False,
        "errors": last_err.get("errors") or [],
        "warnings": last_err.get("warnings") or [],
    }


def get_rules_payload() -> dict[str, Any]:
    path = Path(RULES_PATH)
    records = db.list_strategy_records()
    strategies: list[dict[str, Any]] = []
    for rec in records:
        conds = []
        for c in rec.get("conditions", []):
            rule = get_rule(c["rule_type"])
            conds.append(
                {
                    **c,
                    "rule_label": rule.label if rule else "未知條件類型",
                    "params_text": format_params_text(rule, c.get("params") or {}) if rule else "",
                }
            )
        strategies.append({**rec, "conditions": conds})
    meta = db.get_rules_meta()
    last_err = meta.get("last_error") or {}
    return {
        "excel_path": str(path),
        "excel_exists": path.exists(),
        "file_mtime": path.stat().st_mtime if path.exists() else None,
        "meta": {
            "source_path": meta.get("source_path"),
            "imported_at": meta.get("imported_at"),
            "file_mtime": meta.get("file_mtime"),
            "error_at": last_err.get("at"),
        },
        "errors": last_err.get("errors") or [],
        "warnings": last_err.get("warnings") or [],
        "strategies": strategies,
        "rule_types": rule_types_payload(),
    }


def template_bytes() -> bytes:
    return config_io.workbook_bytes(load_strategies())
