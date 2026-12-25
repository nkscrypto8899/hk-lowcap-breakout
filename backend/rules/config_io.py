# -*- coding: utf-8 -*-
"""Excel（data/rules.xlsx）讀寫：策略／條件工作表解析、驗證、產生範本。"""
from __future__ import annotations

import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation

from . import all_rules, format_params_text, get_rule, parse_params_text, resolve_params, rule_types_payload
from .base import parse_bool
from .engine import Condition, Strategy

STRATEGY_SHEET = "策略"
CONDITION_SHEET = "條件"
HELP_SHEET = "說明"

STRATEGY_HEADERS = ["策略ID", "策略名稱", "啟用", "組間邏輯", "冷卻期(日)", "備註"]
CONDITION_HEADERS = ["策略ID", "組別", "順序", "條件類型", "參數", "啟用", "備註"]


@dataclass
class ParsedRules:
    strategies: list[Strategy] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source: str = ""

    @property
    def ok(self) -> bool:
        return not self.errors and bool(self.strategies)

    def summary(self) -> dict[str, Any]:
        enabled_s = [s for s in self.strategies if s.enabled]
        conds = sum(len(s.active_conditions()) for s in self.strategies)
        return {
            "strategy_count": len(self.strategies),
            "enabled_strategy_count": len(enabled_s),
            "condition_count": conds,
        }


def _norm_header(v: Any) -> str:
    return str(v or "").strip().replace(" ", "").replace("\n", "").replace("\r", "")


def _is_blank_row(row: tuple[Any, ...]) -> bool:
    return all(c is None or str(c).strip() == "" for c in row)


def _read_table(ws: Any, required: list[str]) -> list[dict[str, Any]]:
    rows = list(ws.iter_rows(values_only=True))
    header_idx: int | None = None
    norm_headers: list[str] = []
    for i, row in enumerate(rows[:15]):
        if row is None:
            continue
        norm = [_norm_header(c) for c in row]
        if all(h in norm for h in required):
            header_idx = i
            norm_headers = norm
            break
    if header_idx is None:
        raise ValueError(f"找不到標題行（需要欄位：{', '.join(required)}）")
    col = {h: norm_headers.index(h) for h in required}
    out: list[dict[str, Any]] = []
    for offset, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        if row is None or _is_blank_row(row):
            continue
        first = row[0] if row else None
        if first is not None and str(first).strip().startswith("#"):
            continue
        rec = {h: (row[col[h]] if col[h] < len(row) else None) for h in required}
        rec["_row"] = offset
        out.append(rec)
    return out


def _parse_int_cell(
    val: Any, default: int, label: str, row_no: int, errors: list[str], min_value: int = 0
) -> int:
    if val is None or str(val).strip() == "":
        return default
    if isinstance(val, bool):
        errors.append(f"{label}第 {row_no} 行：需要 ≥ {min_value} 的整數（收到 {val!r}）")
        return default
    try:
        f = float(str(val).strip())
        iv = int(round(f))
        if abs(f - iv) > 1e-9 or iv < min_value:
            raise ValueError
        return iv
    except Exception:
        errors.append(f"{label}第 {row_no} 行：需要 ≥ {min_value} 的整數（收到 {val!r}）")
        return default


def _parse_group_logic(val: Any) -> str:
    raw = str(val or "").strip().upper()
    if raw in ("", "OR", "ANY", "或", "任何"):
        return "OR"
    if raw in ("AND", "ALL", "且", "全部"):
        return "AND"
    raise ValueError(f"組間邏輯只可填 OR 或 AND（收到 {val!r}）")


def parse_excel_bytes(data: bytes, source: str = "rules.xlsx") -> ParsedRules:
    result = ParsedRules(source=source)
    errors = result.errors
    warnings = result.warnings
    try:
        wb = load_workbook(io.BytesIO(data), data_only=True, read_only=False)
    except Exception as exc:
        errors.append(f"無法讀取 Excel 檔案：{exc}")
        return result

    for name in (STRATEGY_SHEET, CONDITION_SHEET):
        if name not in wb.sheetnames:
            errors.append(f"缺少工作表「{name}」")
    if errors:
        return result

    # ---------- 策略 ----------
    try:
        s_rows = _read_table(wb[STRATEGY_SHEET], STRATEGY_HEADERS)
    except Exception as exc:
        errors.append(f"「{STRATEGY_SHEET}」工作表：{exc}")
        s_rows = []

    strategies: list[Strategy] = []
    by_id: dict[str, Strategy] = {}
    for rec in s_rows:
        row_no = rec["_row"]
        sid = str(rec.get("策略ID") or "").strip()
        if not sid:
            errors.append(f"「{STRATEGY_SHEET}」第 {row_no} 行：策略ID 不可空白")
            continue
        if sid in by_id:
            errors.append(f"「{STRATEGY_SHEET}」第 {row_no} 行：策略ID {sid!r} 重複")
            continue
        try:
            enabled = parse_bool(rec.get("啟用"), True)
        except Exception as exc:
            errors.append(f"「{STRATEGY_SHEET}」第 {row_no} 行：啟用 {exc}")
            enabled = True
        try:
            logic = _parse_group_logic(rec.get("組間邏輯"))
        except Exception as exc:
            errors.append(f"「{STRATEGY_SHEET}」第 {row_no} 行：{exc}")
            logic = "OR"
        cooldown = _parse_int_cell(
            rec.get("冷卻期(日)"), 5, f"「{STRATEGY_SHEET}」", row_no, errors, min_value=0
        )
        st = Strategy(
            id=sid,
            name=str(rec.get("策略名稱") or sid).strip() or sid,
            enabled=enabled,
            group_logic=logic,
            cooldown_days=cooldown,
            note=str(rec.get("備註") or "").strip(),
            conditions=[],
        )
        strategies.append(st)
        by_id[sid] = st

    if not strategies and not errors:
        errors.append(f"「{STRATEGY_SHEET}」沒有任何策略")

    # ---------- 條件 ----------
    try:
        c_rows = _read_table(wb[CONDITION_SHEET], CONDITION_HEADERS)
    except Exception as exc:
        errors.append(f"「{CONDITION_SHEET}」工作表：{exc}")
        c_rows = []

    seen_keys: set[tuple[str, str, int]] = set()
    auto_seq: dict[str, int] = {}
    for rec in c_rows:
        row_no = rec["_row"]
        sid = str(rec.get("策略ID") or "").strip()
        if not sid:
            errors.append(f"「{CONDITION_SHEET}」第 {row_no} 行：策略ID 不可空白")
            continue
        if sid not in by_id:
            errors.append(f"「{CONDITION_SHEET}」第 {row_no} 行：策略ID {sid!r} 不在「{STRATEGY_SHEET}」工作表")
            continue
        group_key = str(rec.get("組別") or "A").strip() or "A"
        raw_seq = rec.get("順序")
        if raw_seq is None or str(raw_seq).strip() == "":
            auto_seq[sid] = auto_seq.get(sid, 0) + 1
            seq = auto_seq[sid]
        else:
            seq = _parse_int_cell(raw_seq, 0, f"「{CONDITION_SHEET}」", row_no, errors, min_value=0)
        rule_type = str(rec.get("條件類型") or "").strip().lower()
        if not rule_type:
            errors.append(f"「{CONDITION_SHEET}」第 {row_no} 行：條件類型不可空白")
            continue
        rule = get_rule(rule_type)
        if rule is None:
            avail = ", ".join(r.type for r in all_rules())
            errors.append(
                f"「{CONDITION_SHEET}」第 {row_no} 行：未知條件類型 {rule_type!r}（可用：{avail}）"
            )
            continue
        try:
            raw_params = parse_params_text(rec.get("參數"))
        except Exception as exc:
            errors.append(f"「{CONDITION_SHEET}」第 {row_no} 行：{exc}")
            continue
        params, p_errors = resolve_params(rule, raw_params)
        for pe in p_errors:
            errors.append(f"「{CONDITION_SHEET}」第 {row_no} 行（{rule_type}）：{pe}")
        try:
            enabled = parse_bool(rec.get("啟用"), True)
        except Exception as exc:
            errors.append(f"「{CONDITION_SHEET}」第 {row_no} 行：啟用 {exc}")
            enabled = True
        key = (sid, group_key, seq)
        if key in seen_keys:
            warnings.append(
                f"「{CONDITION_SHEET}」第 {row_no} 行：策略 {sid} 組別 {group_key} 順序 {seq} 重複（會按先後次序執行）"
            )
        seen_keys.add(key)
        by_id[sid].conditions.append(
            Condition(
                group_key=group_key,
                seq=seq,
                rule_type=rule_type,
                params=params,
                enabled=enabled,
                note=str(rec.get("備註") or "").strip(),
                row_no=row_no,
            )
        )

    # 每個啟用策略至少一條啟用條件
    for st in strategies:
        if st.enabled and not st.active_conditions():
            errors.append(f"策略 {st.id!r} 已啟用但沒有任何啟用條件")

    result.strategies = strategies
    return result


def parse_excel_file(path: Path | str) -> ParsedRules:
    p = Path(path)
    try:
        data = p.read_bytes()
    except Exception as exc:
        res = ParsedRules(source=str(p))
        res.errors.append(f"無法讀取檔案 {p}：{exc}")
        return res
    return parse_excel_bytes(data, source=str(p))


# ---------------------------------------------------------------------------
# 產生 Excel 範本
# ---------------------------------------------------------------------------
def _default_strategy() -> Strategy:
    specs = [
        ("A", 1, "market_cap", "市值範圍"),
        ("A", 2, "price_range", "股價範圍"),
        ("A", 3, "turnover_min", "最低成交額"),
        ("A", 4, "breakout", "橫行盤整 + 放量向上突破"),
    ]
    conds = []
    for group, seq, rule_type, note in specs:
        rule = get_rule(rule_type)
        params = {p.name: p.default for p in rule.params} if rule else {}
        conds.append(Condition(group_key=group, seq=seq, rule_type=rule_type, params=params, enabled=True, note=note))
    return Strategy(
        id="breakout", name="低市值橫行突破", enabled=True, group_logic="OR",
        cooldown_days=5, note="預設策略（可自行加減條件）", conditions=conds,
    )


def build_workbook(strategies: list[Strategy] | None = None) -> Workbook:
    if not strategies:
        strategies = [_default_strategy()]

    wb = Workbook()
    ws_s = wb.active
    ws_s.title = STRATEGY_SHEET
    ws_c = wb.create_sheet(CONDITION_SHEET)
    ws_h = wb.create_sheet(HELP_SHEET)

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F4E79")
    header_align = Alignment(horizontal="center", vertical="center")

    def write_header(ws: Any, headers: list[str], widths: list[int]) -> None:
        ws.append(headers)
        for idx, _ in enumerate(headers, start=1):
            c = ws.cell(row=1, column=idx)
            c.font = header_font
            c.fill = header_fill
            c.alignment = header_align
            ws.column_dimensions[get_column_letter(idx)].width = widths[idx - 1]
        ws.freeze_panes = "A2"

    write_header(ws_s, STRATEGY_HEADERS, [16, 24, 8, 12, 12, 30])
    for st in strategies:
        ws_s.append([
            st.id, st.name, "Y" if st.enabled else "N", st.group_logic,
            int(st.cooldown_days), st.note,
        ])

    write_header(ws_c, CONDITION_HEADERS, [16, 8, 8, 18, 72, 8, 30])
    for st in strategies:
        for cond in sorted(st.conditions, key=lambda c: (c.group_key, c.seq, c.rule_type)):
            rule = get_rule(cond.rule_type)
            params_text = format_params_text(rule, cond.params) if rule else ""
            ws_c.append([
                st.id, cond.group_key, int(cond.seq), cond.rule_type, params_text,
                "Y" if cond.enabled else "N", cond.note,
            ])

    # 下拉選單
    dv_yn = DataValidation(type="list", formula1='"Y,N"', allow_blank=True)
    ws_s.add_data_validation(dv_yn)
    dv_yn.add("C2:C200")
    dv_logic = DataValidation(type="list", formula1='"OR,AND"', allow_blank=True)
    ws_s.add_data_validation(dv_logic)
    dv_logic.add("D2:D200")
    dv_c_yn = DataValidation(type="list", formula1='"Y,N"', allow_blank=True)
    ws_c.add_data_validation(dv_c_yn)
    dv_c_yn.add("F2:F500")
    types = [r.type for r in all_rules()]
    if types:
        dv_type = DataValidation(type="list", formula1='"' + ",".join(types) + '"', allow_blank=True)
        ws_c.add_data_validation(dv_type)
        dv_type.add("D2:D500")

    # 說明工作表
    h_font = Font(bold=True, size=14, color="1F4E79")
    sec_font = Font(bold=True, size=12, color="1F4E79")
    note_font = Font(size=10, color="555555")
    ws_h["A1"] = "掃描規則設定說明（data/rules.xlsx）"
    ws_h["A1"].font = h_font
    notes = [
        "1. 「策略」工作表：每行一個策略。組間邏輯 OR = 任何一組條件通過即可；AND = 所有組別都要通過。",
        "2. 「條件」工作表：每行一個條件；同一策略同一「組別」內全部條件要通過（AND）。",
        "3. 條件類型只可揀「可用條件類型」表列出的類型；新類型需在程式加規則插件。",
        "4. 參數寫法：key=value; key=value（分號或換行分隔）。百分比可寫 15% 或 0.15；金額可寫 3億、500萬。",
        "5. 改完 Excel 後，在 Dashboard「規則」分頁按「重新載入 rules.xlsx」，或直接上傳新檔。匯入有錯會保留上一版有效規則。",
        "6. 啟用欄填 Y／N；填 N 的策略或條件會被保留但不參與掃描。",
        "7. 改參數：在「條件」工作表找對應「策略ID」＋「條件類型」，直接改「參數」欄（key=value; key=value），儲存後去 Dashboard「規則」分頁按「重新載入 rules.xlsx」。",
        "8. 新增策略：在「策略」工作表加一行（策略ID 不可重複、啟用填 Y）；再在「條件」工作表加至少一行相同策略ID（組別預設 A、順序 1,2,…）。",
        "9. 完整圖文教學（所有參數、例子、常見錯誤）：Dashboard「規則」分頁按「使用教學」，或打開 rules_guide.html。",
    ]
    r = 3
    for line in notes:
        ws_h.cell(row=r, column=1, value=line).font = note_font
        r += 1
    r += 1
    ws_h.cell(row=r, column=1, value="可用條件類型").font = sec_font
    r += 1
    help_headers = ["條件類型", "中文名", "需要數據", "參數（key=預設值）", "說明"]
    for idx, h in enumerate(help_headers, start=1):
        c = ws_h.cell(row=r, column=idx, value=h)
        c.font = header_font
        c.fill = header_fill
    r += 1
    for rt in rule_types_payload():
        ws_h.cell(row=r, column=1, value=rt["type"])
        ws_h.cell(row=r, column=2, value=rt["label"])
        ws_h.cell(row=r, column=3, value=", ".join(rt["requires"]))
        ws_h.cell(row=r, column=4, value=rt["example"])
        ws_h.cell(row=r, column=5, value=rt["description"])
        r += 1
    r += 1
    ws_h.cell(row=r, column=1, value="參數詳細說明").font = sec_font
    r += 1
    detail_headers = ["條件類型", "參數", "名稱", "類型／單位", "預設值", "說明"]
    for idx, h in enumerate(detail_headers, start=1):
        c = ws_h.cell(row=r, column=idx, value=h)
        c.font = header_font
        c.fill = header_fill
    r += 1
    for rt in rule_types_payload():
        for p in rt["params"]:
            unit_txt = p["type"] + (f" / {p['unit']}" if p.get("unit") else "")
            ws_h.cell(row=r, column=1, value=rt["type"])
            ws_h.cell(row=r, column=2, value=p["name"])
            ws_h.cell(row=r, column=3, value=p["label"])
            ws_h.cell(row=r, column=4, value=unit_txt)
            ws_h.cell(row=r, column=5, value=str(p.get("default")))
            ws_h.cell(row=r, column=6, value=p.get("description") or "")
            r += 1
    for col_idx, width in enumerate([18, 22, 18, 46, 60, 30], start=1):
        ws_h.column_dimensions[get_column_letter(col_idx)].width = width

    return wb


def workbook_bytes(strategies: list[Strategy] | None = None) -> bytes:
    wb = build_workbook(strategies)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
