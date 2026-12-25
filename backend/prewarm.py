# -*- coding: utf-8 -*-
"""
免費預熱／更新日線快取（不需要開 Dashboard，不需要 Futu OpenD，不消耗 Futu 額度）。

用法（在 backend 目錄）：
  python prewarm.py                          # 依 settings 市值範圍，更新全部候選日線快取
  python prewarm.py --limit 50 --workers 4   # 只做頭 50 隻、4 線程並行
  python prewarm.py --force                  # 即使快取已最新都重新下載
  python prewarm.py --max-cap-yi 3           # 覆寫市值上限（億 HKD）
  python prewarm.py --codes 00021,00022,00700
  python prewarm.py --codes-file codes.txt --source-order eastmoney,tencent_sina
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import db
import free_data as fd
from config import CACHE_DIR, DATA_DIR, Settings


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="免費預熱港股日線快取（騰訊日線 × 新浪 qfq 因子；可選東方財富）")
    p.add_argument("--limit", type=int, default=0, help="最多處理多少隻（0=不限）")
    p.add_argument("--workers", type=int, default=3, help="並行下載線程數（預設 3；太高可能被限流）")
    p.add_argument("--force", action="store_true", help="即使快取已是最新都重新下載")
    p.add_argument("--codes", default=None, help="逗號分隔代碼，例：00021,00022,00700")
    p.add_argument("--codes-file", default=None, help="每行一個代碼的文字檔")
    p.add_argument("--source-order", default=None, help="覆寫來源順序：tencent_sina / eastmoney,tencent_sina / eastmoney")
    p.add_argument("--sleep", type=float, default=None, help="覆寫每隻下載後休息秒數（單線程時生效）")
    p.add_argument("--min-cap-yi", type=float, default=None, help="覆寫市值下限（億 HKD）")
    p.add_argument("--max-cap-yi", type=float, default=None, help="覆寫市值上限（億 HKD）")
    return p.parse_args()


def _filter_candidates(settings: Settings, snaps: dict, universe: list) -> list[tuple[str, str, float]]:
    out: list[tuple[str, str, float]] = []
    for stock in universe:
        row = snaps.get(stock.code)
        if not row:
            continue
        cap = fd.market_cap_from_snapshot(row)
        if cap is None or cap <= 0:
            continue
        if cap < settings.min_market_cap_hkd or cap > settings.max_market_cap_hkd:
            continue
        if row.get("suspension") is True:
            continue
        price = fd.safe_float(row.get("last_price")) or 0.0
        turnover = fd.safe_float(row.get("turnover")) or 0.0
        if settings.min_price_hkd > 0 and price < settings.min_price_hkd:
            continue
        if settings.min_avg_turnover_hkd > 0 and turnover < settings.min_avg_turnover_hkd:
            continue
        out.append((stock.code, stock.name, cap))
    return out


def run_prewarm(
    settings: Settings,
    *,
    force: bool = False,
    workers: int = 3,
    limit: int = 0,
    codes: list[str] | None = None,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """更新日線快取（可供 CLI 或每日 job 呼叫）。回傳統計 dict；永遠唔會因個別股票失敗而 raise。"""
    t0 = time.time()
    expected = fd.latest_completed_trade_date(settings)
    log(f"免費日線預熱／更新；預期最後交易日：{expected}；來源順序：{settings.data_source_order}")

    # ---- 決定要處理哪些股票 ----
    explicit_codes = [fd.code_to_hk(c) for c in (codes or []) if str(c).strip()]
    if explicit_codes:
        uniq_codes = sorted(set(explicit_codes))
        snaps, errs = fd.fetch_tencent_quotes(uniq_codes, settings)
        candidates = [
            (c, (snaps.get(c) or {}).get("name") or c, fd.market_cap_from_snapshot(snaps.get(c) or {}) or 0.0)
            for c in uniq_codes
        ]
    else:
        log("取得 HKEX 主板名單及騰訊行情快照...")
        universe, snaps, errs, label = fd.get_universe_and_snapshots(
            settings,
            on_progress=lambda done, total: log(f"  行情快照 {done}/{total}")
            if done == total or done % 600 == 0
            else None,
        )
        log(f"  名單：{label}；行情錯誤 {len(errs)}")
        candidates = _filter_candidates(settings, snaps, universe)
    if limit and limit > 0:
        candidates = candidates[:limit]
    if not candidates:
        msg = "沒有符合條件的股票。"
        log(msg)
        return {
            "ok": False,
            "fatal": True,
            "error": msg,
            "expected_last_date": expected,
            "total": 0,
            "cache": 0,
            "downloaded": 0,
            "failed": 0,
            "failures": [],
        }

    workers = max(1, int(workers))
    total = len(candidates)
    log(
        f"待處理 {total} 隻；workers={workers}；強制更新={force}；"
        f"市值範圍 {settings.min_market_cap_hkd / 1e8:.2f}-{settings.max_market_cap_hkd / 1e8:.2f} 億 HKD"
    )

    state = fd.FetchState.from_settings(settings)
    lock = threading.Lock()
    stats = {"cache": 0, "downloaded": 0, "failed": 0}
    failures: list[tuple[str, str]] = []

    def task(item: tuple[str, str, float]):
        code, name, _cap = item
        if not force:
            df = fd.load_cached_kline(code, CACHE_DIR, expected)
            if df is not None:
                return code, "cache", len(df), str(df["date"].iloc[-1]), str(df["source"].iloc[-1])
        try:
            df = fd.fetch_history_kline(code, settings, state=state, name=name, end=expected)
            if df is None or df.empty:
                return code, "failed", 0, "", "無日線資料"
            fd.save_kline_cache(code, df, CACHE_DIR)
            if workers == 1 and settings.kline_batch_pause_sec > 0:
                time.sleep(settings.kline_batch_pause_sec)
            return code, "downloaded", len(df), str(df["date"].iloc[-1]), str(df["source"].iloc[-1])
        except Exception as exc:
            return code, "failed", 0, "", f"{type(exc).__name__}: {exc}"

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = {ex.submit(task, item): item for item in candidates}
        for fut in as_completed(futures):
            code, status, rows, last_date, detail = fut.result()
            with lock:
                done += 1
                stats[status] += 1
                if status == "failed":
                    failures.append((code, detail))
            if status == "failed":
                log(f"  [FAIL] {code}: {detail}")
            if done % 20 == 0 or done == total:
                log(
                    f"[{done}/{total}] 快取 {stats['cache']}、新下載 {stats['downloaded']}、失敗 {stats['failed']} "
                    f"（最近：{code} {status} {rows} 行 {last_date} {detail}）"
                )

    stats_out = fd.write_cache_stats(CACHE_DIR)
    fail_path = DATA_DIR / "prewarm_failed.csv"
    if failures:
        import pandas as pd

        pd.DataFrame(failures, columns=["code", "error"]).to_csv(fail_path, index=False, encoding="utf-8-sig")
    elif fail_path.exists():
        try:
            fail_path.unlink()
        except Exception:
            pass

    elapsed = time.time() - t0
    log(
        f"預熱完成：{total} 隻（快取 {stats['cache']}、新下載 {stats['downloaded']}、失敗 {stats['failed']}），"
        f"耗時 {elapsed:.1f} 秒"
    )
    log(
        f"快取總計：{stats_out.get('files')} 隻、最新日期 {stats_out.get('latest_date')}、來源 {stats_out.get('by_source')}"
    )
    return {
        "ok": True,
        "fatal": False,
        "expected_last_date": expected,
        "total": total,
        "cache": stats["cache"],
        "downloaded": stats["downloaded"],
        "failed": stats["failed"],
        "failures": failures,
        "cache_stats": stats_out,
        "elapsed_sec": round(elapsed, 1),
    }


def main() -> int:
    args = parse_args()
    settings = db.get_settings()
    data = settings.to_dict()
    if args.source_order:
        data["data_source_order"] = args.source_order
    if args.sleep is not None:
        data["kline_batch_pause_sec"] = args.sleep
    if args.min_cap_yi is not None:
        data["min_market_cap_hkd"] = args.min_cap_yi * 1e8
    if args.max_cap_yi is not None:
        data["max_market_cap_hkd"] = args.max_cap_yi * 1e8
    settings = Settings.from_dict(data)

    codes: list[str] = []
    if args.codes:
        codes = [c for c in args.codes.replace(" ", ",").split(",") if c]
    elif args.codes_file:
        codes = Path(args.codes_file).read_text(encoding="utf-8-sig").split()

    res = run_prewarm(settings, force=args.force, workers=args.workers, limit=args.limit, codes=codes or None)
    if res.get("fatal"):
        return 1
    return 0 if res.get("failed", 0) == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
