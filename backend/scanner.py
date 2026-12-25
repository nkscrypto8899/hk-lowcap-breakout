from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any, Callable

import db
import free_data as fd
from config import CACHE_DIR, Settings
from rules import service as rules_service
from rules.engine import StockContext, Strategy, StrategyResult, evaluate_strategy, prefilter_strategy


def _try_insert_signal(
    run_id: int,
    strategy: Strategy,
    result: StrategyResult,
    code: str,
    name: str,
    signal_date: str,
    market_cap: float | None,
    last_close: float | None,
) -> int:
    """檢查冷卻期並寫入訊號；回傳新增數（0/1）。"""
    if strategy.cooldown_days > 0:
        recent = db.get_recent_signal_dates(
            code, strategy.cooldown_days, strategy_id=strategy.id
        )
        if signal_date in recent:
            db.add_scan_error(
                run_id,
                f"[{strategy.id}] 冷卻期內跳過重複訊號",
                code=code,
                stage="signal",
            )
            return 0

    m = dict(result.metrics or {})
    reason = {
        "summary": result.reason,
        "strategy_id": strategy.id,
        "strategy_name": strategy.name,
        "matched_group": result.matched_group,
        "conditions": [
            {
                "rule_type": c.rule_type,
                "label": c.label,
                "passed": bool(c.passed),
                "reason": c.reason,
                "metrics": c.metrics or {},
            }
            for c in (result.conditions or [])
        ],
        **m,
    }
    close_price = m.get("close")
    if close_price is None:
        close_price = m.get("last_price")
    if close_price is None:
        close_price = m.get("end_close")
    if close_price is None:
        close_price = last_close

    sig = {
        "run_id": run_id,
        "strategy_id": strategy.id,
        "code": code,
        "name": name,
        "signal_date": signal_date,
        "market_cap_hkd": market_cap,
        "close_price": close_price,
        "breakout_level": m.get("breakout_level"),
        "breakout_pct": m.get("breakout_pct"),
        "volume": m.get("volume"),
        "avg_volume": m.get("avg_volume"),
        "volume_ratio": m.get("volume_ratio"),
        "range_pct": m.get("range_pct"),
        "consolidation_days": m.get("consolidation_days"),
        "reason_json": json.dumps(reason, ensure_ascii=False, default=str),
        "metrics_json": json.dumps(m, ensure_ascii=False, default=str),
    }
    return 1 if db.insert_signal(sig) else 0


def run_scan(
    settings: Settings,
    trigger_type: str = "manual",
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """免費數據 + 規則引擎掃描流程（不需 Futu OpenD、不消耗 Futu 額度）：
    1) HKEX 官方主板正股名單 + 騰訊行情快照
    2) 用各啟用策略的 snapshot 條件預篩（唔使為所有股票讀 K 線）
    3) 只為需要日線的候選代碼準備 3 年日線：先讀本機快取，過期／缺少才以免費來源下載
    4) 對每隻股票執行各策略的完整規則集；命中寫入 signals（附 strategy_id / metrics_json）
    """
    params = settings.to_dict()
    run_id = db.create_scan_run(trigger_type, params)

    def emit(stage: str, message: str, **extra: Any) -> None:
        if on_progress:
            on_progress({"stage": stage, "message": message, "run_id": run_id, **extra})

    try:
        emit(
            "init",
            "免費數據模式：HKEX 主板名單 + 騰訊行情 + 騰訊日線／新浪 qfq 因子（免 Futu 額度）",
        )
        try:
            rules_service.ensure_rules(settings=settings)
        except Exception as exc:
            db.add_scan_error(run_id, f"自動載入規則失敗：{exc}", stage="rules")
        strategies = [s for s in rules_service.load_strategies() if s.enabled]
        if not strategies:
            raise RuntimeError(
                "沒有任何啟用中的掃描策略，請檢查 data/rules.xlsx 或 Dashboard「規則」分頁。"
            )
        emit(
            "rules",
            "啟用策略 %d 個：%s" % (len(strategies), "、".join(s.name or s.id for s in strategies)),
        )

        # ---------- Step 1: HKEX 主板正股 universe + 騰訊行情快照 ----------
        emit("universe", "正在取得 HKEX 主板正股名單及騰訊行情快照...")

        def _snap_progress(done: int, total: int) -> None:
            emit(
                "market_cap",
                f"步驟 1/2：騰訊行情快照 {done}/{total}",
                done=done,
                total=total,
            )

        universe, snaps, snap_errors, universe_label = fd.get_universe_and_snapshots(
            settings, on_progress=_snap_progress
        )
        universe_count = len(universe)
        db.update_scan_run(run_id, universe_count=universe_count)
        emit(
            "universe",
            f"香港主板正股清單：{universe_count} 隻（{universe_label}）",
            count=universe_count,
        )

        if universe_count == 0:
            raise RuntimeError("未取得任何港股主板股票，請檢查網絡或 HKEX 名單快取。")

        # ---------- Step 2: 用規則的 snapshot 條件預篩（每個策略獨立判斷） ----------
        candidate_map: dict[str, dict[str, Any]] = {}
        order: list[str] = []
        for stock in universe:
            row = snaps.get(stock.code)
            if not row:
                continue
            if row.get("suspension") is True:
                continue
            cap = fd.market_cap_from_snapshot(row)
            last_price = fd.safe_float(row.get("last_price")) or 0.0
            turnover = fd.safe_float(row.get("turnover")) or 0.0
            ctx = StockContext(
                code=stock.code,
                name=stock.name,
                snapshot=row,
                market_cap_hkd=cap if (cap is not None and cap > 0) else None,
                last_price=last_price if last_price > 0 else None,
                turnover_hkd=turnover,
            )
            snap_strats: list[Strategy] = []
            kline_strats: list[Strategy] = []
            for strat in strategies:
                pf = prefilter_strategy(strat, ctx)
                if pf.state == "dead":
                    continue
                if pf.state == "pass_snapshot":
                    snap_strats.append(strat)
                elif pf.state == "need_kline":
                    kline_strats.append(strat)
            if not snap_strats and not kline_strats:
                continue
            candidate_map[stock.code] = {
                "code": stock.code,
                "name": stock.name,
                "market_cap_hkd": cap,
                "last_price": last_price,
                "turnover_hkd": turnover,
                "ctx": ctx,
                "snap_strats": snap_strats,
                "kline_strats": kline_strats,
            }
            order.append(stock.code)
            if settings.max_candidates_per_scan > 0 and len(order) >= settings.max_candidates_per_scan:
                break

        for code, msg in snap_errors[:50]:
            db.add_scan_error(run_id, msg, code=code, stage="market_cap")
        db.update_scan_run(
            run_id,
            market_cap_matched_count=len(order),
            error_count=len(snap_errors),
        )

        if not order:
            msg = "沒有股票符合目前任何啟用策略的條件。"
            db.finish_scan_run(run_id, "success", msg)
            emit("done", msg)
            return {
                "run_id": run_id,
                "status": "success",
                "universe_count": universe_count,
                "market_cap_matched_count": 0,
                "scanned_count": 0,
                "from_cache": 0,
                "downloaded": 0,
                "pending": 0,
                "stale": 0,
                "failed": 0,
                "signal_count": 0,
                "strategy_count": len(strategies),
                "message": msg,
            }

        candidates = [candidate_map[c] for c in order]
        db.save_scan_candidates(
            run_id,
            [
                {"code": c["code"], "name": c["name"], "market_cap_hkd": c["market_cap_hkd"]}
                for c in candidates
            ],
        )
        total = len(candidates)
        emit(
            "market_cap",
            f"步驟 1 完成：規則快照篩選後候選 {total} 隻；下一步只為需要日線嘅股票準備／更新 3 年日線。",
            count=total,
        )

        expected_last_date = fd.latest_completed_trade_date(settings)
        emit(
            "data_source",
            f"免費日線來源：{settings.data_source_order}；預期最後交易日：{expected_last_date or '未知'}（不需 Futu 額度）",
        )
        state = fd.FetchState.from_settings(settings)

        signal_count = 0

        # 只用 snapshot 規則已通過嘅策略（唔需要日線）
        for c in candidates:
            for strat in c["snap_strats"]:
                result = evaluate_strategy(strat, c["ctx"])
                if result.passed:
                    signal_date = expected_last_date or datetime.now().strftime("%Y-%m-%d")
                    signal_count += _try_insert_signal(
                        run_id, strat, result, c["code"], c["name"], signal_date,
                        c["market_cap_hkd"], c["last_price"],
                    )

        # ---------- Step 3+4: 先快取，缺少／過期才用免費來源下載；再跑完整規則 ----------
        scanned = 0
        downloaded = 0
        from_cache = 0
        stale = 0
        failed = 0
        cache_items: list[dict[str, Any]] = []
        name_by_code = {s.code: s.name for s in universe}

        for idx, c in enumerate(candidates, 1):
            code = c["code"]
            name = c["name"] or name_by_code.get(code, "")
            emit(
                "kline_download",
                f"步驟 2/2：日線 {idx}/{total}：{code}",
                done=idx - 1,
                total=total,
                code=code,
            )
            try:
                if not c["kline_strats"]:
                    # 只需 snapshot 規則，唔使讀日線
                    scanned += 1
                    db.update_scan_run(run_id, scanned_count=scanned, signal_count=signal_count)
                    emit(
                        "kline_download",
                        f"步驟 2/2：{code}（快照規則已處理，無需日線）",
                        done=idx,
                        total=total,
                        code=code,
                    )
                    continue

                df = fd.load_cached_kline(code, CACHE_DIR, expected_last_date)
                used_cache = df is not None
                display_name = name or name_by_code.get(code, "")

                # 快照當日零成交（停牌／無交易）而快取過舊：唔重新下載，直接用舊快取並在下面標記 stale 略過訊號
                if df is None and expected_last_date:
                    snap_row = snaps.get(code) or {}
                    if (fd.safe_float(snap_row.get("turnover")) or 0.0) <= 0:
                        df = fd.load_cached_kline(code, CACHE_DIR)  # 不檢查新鮮度
                        used_cache = df is not None

                if used_cache:
                    from_cache += 1
                    db.update_candidate_status(run_id, code, "cached")
                else:
                    df = fd.fetch_history_kline(
                        code, settings, state=state, name=display_name, end=expected_last_date
                    )
                    if df is None or df.empty:
                        failed += 1
                        db.add_scan_error(run_id, "無日線資料", code=code, stage="kline")
                        db.update_candidate_status(run_id, code, "failed", "無日線資料")
                        continue
                    fd.save_kline_cache(code, df, CACHE_DIR)
                    downloaded += 1
                    db.update_candidate_status(run_id, code, "downloaded")

                last_kline_date = ""
                if "date" in df.columns and len(df):
                    dates = df["date"].dropna().astype(str).tolist()
                    if dates:
                        last_kline_date = dates[-1]

                last_close = fd.safe_float(df["close"].iloc[-1]) if "close" in df.columns and len(df) else None
                cache_items.append(
                    {
                        "code": code,
                        "name": display_name,
                        "market_cap_hkd": c["market_cap_hkd"],
                        "last_price": last_close,
                        "last_kline_date": last_kline_date,
                    }
                )

                # 騰訊日線唔會為停牌日補零成交行：最後日期早於預期交易日 → 停牌／無最新成交，略過訊號
                if expected_last_date and last_kline_date and last_kline_date < expected_last_date:
                    stale += 1
                    db.update_candidate_status(
                        run_id, code, "stale",
                        f"日線最後日期 {last_kline_date} 早於 {expected_last_date}（停牌或無最新成交）",
                    )
                    scanned += 1
                    db.update_scan_run(run_id, scanned_count=scanned, signal_count=signal_count)
                    emit(
                        "kline_download",
                        f"步驟 2/2：日線 {idx}/{total}：{code}（日線過舊，略過訊號）",
                        done=idx,
                        total=total,
                        code=code,
                    )
                    if (not used_cache) and settings.kline_batch_pause_sec > 0 and idx < total:
                        time.sleep(settings.kline_batch_pause_sec)
                    continue

                ctx = StockContext(
                    code=code,
                    name=display_name,
                    snapshot=snaps.get(code) or {},
                    kline=df,
                    last_trade_date=last_kline_date,
                    market_cap_hkd=c["market_cap_hkd"],
                    last_price=c["last_price"],
                    turnover_hkd=c["turnover_hkd"],
                )
                signal_date = last_kline_date or datetime.now().strftime("%Y-%m-%d")
                for strat in c["kline_strats"]:
                    result = evaluate_strategy(strat, ctx)
                    if result.passed:
                        signal_count += _try_insert_signal(
                            run_id, strat, result, code, display_name, signal_date,
                            c["market_cap_hkd"], last_close,
                        )

                scanned += 1
                db.update_scan_run(run_id, scanned_count=scanned, signal_count=signal_count)
                emit(
                    "kline_download",
                    f"步驟 2/2：日線 {idx}/{total}：{code}（{'快取' if used_cache else '已下載'}）",
                    done=idx,
                    total=total,
                    code=code,
                )

                # 免費來源禮貌性節奏（只有真正下載才需要；快取唔需要等）
                if (not used_cache) and settings.kline_batch_pause_sec > 0 and idx < total:
                    time.sleep(settings.kline_batch_pause_sec)

            except Exception as exc:
                failed += 1
                db.add_scan_error(run_id, str(exc), code=code, stage="kline/signal")
                db.update_candidate_status(run_id, code, "failed", str(exc))
                emit(
                    "kline_download",
                    f"步驟 2/2：日線 {idx}/{total}：{code}（失敗：{exc}）",
                    done=idx,
                    total=total,
                    code=code,
                )

        db.upsert_stock_cache(cache_items)
        try:
            fd.write_cache_stats(CACHE_DIR)
        except Exception as exc:
            db.add_scan_error(run_id, f"更新快取統計失敗：{exc}", stage="stats")

        status = "success" if failed == 0 else "partial"
        stale_text = f"，日線過舊（停牌／無最新成交）{stale} 隻" if stale else ""
        msg = (
            f"掃描完成：候選 {total} 隻（快取 {from_cache}、新下載 {downloaded}），"
            f"失敗 {failed} 隻{stale_text}，訊號 {signal_count} 個（策略 {len(strategies)} 個）。"
        )
        db.finish_scan_run(run_id, status, msg)
        emit("done", msg, signal_count=signal_count, done=scanned, total=total)
        return {
            "run_id": run_id,
            "status": status,
            "universe_count": universe_count,
            "market_cap_matched_count": total,
            "scanned_count": scanned,
            "from_cache": from_cache,
            "downloaded": downloaded,
            "pending": 0,
            "stale": stale,
            "failed": failed,
            "signal_count": signal_count,
            "strategy_count": len(strategies),
            "message": msg,
        }
    except Exception as exc:
        msg = str(exc)
        db.finish_scan_run(run_id, "failed", msg)
        db.add_scan_error(run_id, msg, stage="fatal")
        emit("error", msg)
        return {"run_id": run_id, "error": msg}
