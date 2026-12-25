# -*- coding: utf-8 -*-
"""
把 Dashboard 匯出成唯讀靜態網站（GitHub Pages／Cloudflare Pages 用）。

輸出（預設 docs/）：
  index.html               現有 frontend/index.html + 注入 window.__HKLC_STATIC__
  guide.html               rules_guide.html（規則使用教學）
  .nojekyll                避免 GitHub Pages Jekyll 處理
  data/meta.json           健康資訊、最後交易日、最後掃描、產生時間
  data/signals.json        已格式化嘅訊號歷史（normalized）
  data/runs.json           最近掃描紀錄（靜態版重新編號 id=1 最新）
  data/run_errors.json     最新一次掃描嘅錯誤
  data/rules.json          規則（已去掉本機絕對路徑）
  data/kline/HK.xxxxx.json 訊號相關股票日線（compact rows，畫中畫用）
"""
from __future__ import annotations

import copy
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import free_data as fd
import rules.service as rules_service
from config import BASE_DIR, CACHE_DIR, DOCS_DIR, Settings

HKT = timezone(timedelta(hours=8))
STATIC_INJECT_MARKER = "<!--HKLC_STATIC_INJECT-->"
# 靜態日線只保留最近 N 根 K 線（畫中畫預設睇約 80 日，縮放最多約 1.5 年；避免 repo 過大）
KLINE_EXPORT_BARS = 360
RUNTIME_KEYS = (
    "started_at",
    "finished_at",
    "status",
    "trigger_type",
    "universe_count",
    "market_cap_matched_count",
    "scanned_count",
    "signal_count",
    "error_count",
    "message",
)


def _write_json(path: Path, data: Any, *, compact: bool = False) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    if compact:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    else:
        text = json.dumps(data, ensure_ascii=False, indent=1, default=str)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return len(text.encode("utf-8"))


def sanitize_rules_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    """移除本機絕對路徑等資訊，方便公開 static JSON。"""
    src = copy.deepcopy(payload or {})
    src.setdefault("ok", True)
    src["excel_path"] = "data/rules.xlsx"
    src["excel_exists"] = True
    meta = dict(src.get("meta") or {})
    meta["source_path"] = "data/rules.xlsx"
    src["meta"] = meta
    return src


def normalize_runs_for_static(
    runs: Sequence[dict[str, Any]] | None, limit: int = 60
) -> list[dict[str, Any]]:
    """按 started_at 新→舊排序，重新編號 id=1（最新），移除 params_json。"""
    rows = [dict(r) for r in (runs or []) if isinstance(r, dict)]
    rows.sort(key=lambda r: str(r.get("started_at") or ""), reverse=True)
    out: list[dict[str, Any]] = []
    for idx, r in enumerate(rows[: max(1, int(limit))], 1):
        item = {k: r.get(k) for k in RUNTIME_KEYS}
        item["id"] = idx
        out.append(item)
    return out


def _compact_num(v: Any) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
        return None if f != f else f
    except Exception:
        return None


def export_klines(
    docs_dir: Path | str,
    codes: Sequence[str],
    cache_dir: Path | str = CACHE_DIR,
    *,
    keep_only: bool = True,
    max_bars: int = KLINE_EXPORT_BARS,
) -> dict[str, Any]:
    """匯出訊號相關股票日線做 compact JSON；回傳統計。"""
    kdir = Path(docs_dir) / "data" / "kline"
    kdir.mkdir(parents=True, exist_ok=True)
    wanted: set[str] = set()
    written = 0
    kept = 0
    missing: list[str] = []
    total_rows = 0
    total_bytes = 0
    seen: set[str] = set()
    for raw_code in codes:
        if not raw_code:
            continue
        try:
            hk = fd.code_to_hk(raw_code)
        except Exception:
            continue
        if hk in seen:
            continue
        seen.add(hk)
        kfile = kdir / f"{hk}.json"
        wanted.add(kfile.name)
        try:
            df = fd.load_cached_kline(hk, cache_dir)
        except Exception:
            df = None
        if df is None or df.empty:
            missing.append(hk)
            if kfile.exists():
                kept += 1
                wanted.add(kfile.name)
            continue
        rows: list[list[Any]] = []
        try:
            view = df[[c for c in ("date", "open", "high", "low", "close", "volume") if c in df.columns]]
            for rec in view.itertuples(index=False, name=None):
                rows.append(
                    [
                        str(rec[0])[:10],
                        _compact_num(rec[1]),
                        _compact_num(rec[2]),
                        _compact_num(rec[3]),
                        _compact_num(rec[4]),
                        _compact_num(rec[5]),
                    ]
                )
        except Exception:
            # 缺少 volume 等欄位時只匯出 OHLC
            rows = []
            cols = [c for c in ("date", "open", "high", "low", "close") if c in df.columns]
            if "date" in cols and "close" in cols:
                for rec in df[cols].itertuples(index=False, name=None):
                    vals = {c: rec[i] for i, c in enumerate(cols)}
                    rows.append(
                        [
                            str(vals.get("date"))[:10],
                            _compact_num(vals.get("open")),
                            _compact_num(vals.get("high")),
                            _compact_num(vals.get("low")),
                            _compact_num(vals.get("close")),
                            None,
                        ]
                    )
        rows.sort(key=lambda r: str(r[0] or ""))
        if max_bars and max_bars > 0 and len(rows) > int(max_bars):
            rows = rows[-int(max_bars):]
        payload = {"ok": True, "code": hk, "rows": len(rows), "data": rows}
        size = _write_json(kfile, payload, compact=True)
        written += 1
        total_rows += len(rows)
        total_bytes += size

    removed = 0
    if keep_only:
        for p in kdir.glob("*.json"):
            if p.name not in wanted:
                try:
                    p.unlink()
                    removed += 1
                except Exception:
                    pass
    return {
        "codes_requested": len(seen),
        "written": written,
        "kept_existing": kept,
        "missing": missing,
        "removed": removed,
        "total_rows": total_rows,
        "total_bytes": total_bytes,
    }


def export_site(
    docs_dir: Path | str = DOCS_DIR,
    *,
    signals: Sequence[dict[str, Any]],
    runs: Sequence[dict[str, Any]] | None = None,
    rules_payload: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
    latest_errors: Sequence[dict[str, Any]] | None = None,
    cache_dir: Path | str = CACHE_DIR,
    template_path: Path | str | None = None,
    guide_path: Path | str | None = None,
    settings: Settings | None = None,
    export_kline_files: bool = True,
    max_runs: int = 60,
) -> dict[str, Any]:
    docs = Path(docs_dir)
    docs.mkdir(parents=True, exist_ok=True)
    data_dir = docs / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    template = Path(template_path) if template_path else BASE_DIR / "frontend" / "index.html"
    html = template.read_text(encoding="utf-8")
    static_cfg = {"base": "data/", "guide": "guide.html"}
    inject = f"<script>window.__HKLC_STATIC__={json.dumps(static_cfg, ensure_ascii=False)};</script>"
    if STATIC_INJECT_MARKER in html:
        html = html.replace(STATIC_INJECT_MARKER, inject)
    else:
        html = html.replace("</head>", f"  {inject}\n  </head>", 1)
    (docs / "index.html").write_text(html, encoding="utf-8")

    # 訊號（新→舊）
    sigs = [dict(s) for s in (signals or []) if isinstance(s, dict)]
    sigs.sort(
        key=lambda x: (
            str(x.get("signal_date") or ""),
            str(x.get("strategy_id") or ""),
            str(x.get("code") or ""),
        ),
        reverse=True,
    )
    _write_json(data_dir / "signals.json", sigs, compact=True)

    # 規則
    if rules_payload is None:
        try:
            rules_payload = rules_service.get_rules_payload()
        except Exception:
            rules_payload = {"ok": True, "strategies": [], "rule_types": [], "errors": [], "warnings": []}
    rules_out = sanitize_rules_payload(rules_payload)
    _write_json(data_dir / "rules.json", rules_out)

    # 掃描紀錄（靜態重新編號）
    static_runs = normalize_runs_for_static(runs, limit=max_runs)
    _write_json(data_dir / "runs.json", static_runs)

    # 最新掃描錯誤（對應 static_runs[0].id）
    errs = [dict(e) for e in (latest_errors or []) if isinstance(e, dict)]
    for e in errs:
        e.pop("run_id", None)
    _write_json(
        data_dir / "run_errors.json",
        {"run_id": static_runs[0]["id"] if static_runs else None, "errors": errs},
    )

    # meta
    now_utc = datetime.now(timezone.utc).replace(microsecond=0)
    now_hkt = now_utc.astimezone(HKT)
    meta_out: dict[str, Any] = dict(meta or {})
    meta_out.setdefault("ok", True)
    meta_out.setdefault("generated_at", now_utc.isoformat())
    meta_out.setdefault("generated_at_hkt", now_hkt.strftime("%Y-%m-%d %H:%M HKT"))
    meta_out.setdefault("source_order", (settings.data_source_order if settings else "tencent_sina"))
    meta_out.setdefault("cache", {})
    if static_runs:
        meta_out["latest_run"] = static_runs[0]
    else:
        meta_out.setdefault("latest_run", None)
    _write_json(data_dir / "meta.json", meta_out)

    # 規則教學
    guide = Path(guide_path) if guide_path else BASE_DIR / "rules_guide.html"
    if guide.exists():
        shutil.copyfile(guide, docs / "guide.html")

    # GitHub Pages：關閉 Jekyll
    (docs / ".nojekyll").write_text("", encoding="utf-8")

    # 日線（畫中畫用）
    kline_stats: dict[str, Any] = {}
    if export_kline_files:
        codes = [str(s.get("code") or "") for s in sigs]
        kline_stats = export_klines(docs, codes, cache_dir)

    return {
        "docs_dir": str(docs),
        "signals_count": len(sigs),
        "runs_count": len(static_runs),
        "klines": kline_stats,
        "generated_at": meta_out.get("generated_at"),
    }
