# -*- coding: utf-8 -*-
"""
每日 job（GitHub Actions 用；本機亦可執行）：
  lock → 載入規則／歷史訊號（冷卻期用）→ prewarm（可選）→ run_scan
  → 以「最後完成交易日」去重（假期唔重複 send）→ Telegram 通知（0 訊號都 send）
  → 匯出唯讀靜態 Dashboard（docs/）→ 寫 data/state.json、訊號歷史、掃描紀錄

常用：
  python backend/daily_job.py --dry-run --skip-prewarm --skip-scan   # 本機預覽訊息＋匯出 docs
  python backend/daily_job.py --test-send                            # 測試 Telegram 設定
  python backend/daily_job.py --dry-run                              # 完整 prewarm＋掃描但唔發送
  python backend/daily_job.py                                        # 正式每日流程
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import db
import export_static
import free_data as fd
import notify
import prewarm
import rules.service as rules_service
from config import (
    BASE_DIR,
    CACHE_DIR,
    DATA_DIR,
    DOCS_DIR,
    HISTORY_PATH,
    RUNS_HISTORY_PATH,
    STATE_PATH,
    Settings,
)
from scanner import run_scan
from signal_format import format_signal_row, merge_signal_history, signal_key

HKT = timezone(timedelta(hours=8))
STATE_VERSION = 1
HISTORY_KEEP_DAYS = 365
RUNS_KEEP = 60
NOTIFIED_KEY_KEEP_DAYS = 120


# ---------------------------------------------------------------------------
# JSON / state / history I/O
# ---------------------------------------------------------------------------
def _now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def default_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "updated_at": None,
        "last_notified_trade_date": None,
        "last_notified_run_id": None,
        "last_notified_at": None,
        "notified_signal_keys": [],
        "last_scan_date": None,
        "last_scan_status": None,
        "last_scan_message": None,
    }


def save_json_atomic(path: Path | str, data: Any, *, compact: bool = False) -> int:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if compact:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    else:
        text = json.dumps(data, ensure_ascii=False, indent=1, default=str)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)
    return len(text.encode("utf-8"))


def load_state(path: Path | str = STATE_PATH) -> dict[str, Any]:
    p = Path(path)
    st = default_state()
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                st.update(data)
        except Exception:
            pass
    st["version"] = STATE_VERSION
    st["notified_signal_keys"] = [
        str(k) for k in (st.get("notified_signal_keys") or []) if k
    ]
    return st


def _load_json_list(path: Path | str) -> list[dict[str, Any]]:
    p = Path(path)
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [x for x in data if isinstance(x, dict)]


def load_history(path: Path | str = HISTORY_PATH) -> list[dict[str, Any]]:
    return _load_json_list(path)


def load_runs_history(path: Path | str = RUNS_HISTORY_PATH) -> list[dict[str, Any]]:
    return _load_json_list(path)


def save_state(state: dict[str, Any], path: Path | str = STATE_PATH) -> None:
    save_json_atomic(path, state)


def save_history(history: Sequence[dict[str, Any]], path: Path | str = HISTORY_PATH) -> None:
    save_json_atomic(path, list(history), compact=True)


def save_runs_history(
    runs: Sequence[dict[str, Any]], path: Path | str = RUNS_HISTORY_PATH
) -> None:
    save_json_atomic(path, list(runs), compact=True)


# ---------------------------------------------------------------------------
# 通知去重邏輯（可獨立單元測試）
# ---------------------------------------------------------------------------
def decide_notification(
    trade_date: str, state: dict[str, Any], *, force: bool = False
) -> tuple[bool, str]:
    """應否發送每日通知：新交易日→send；同一／舊交易日→skip；force→send。"""
    td = str(trade_date or "")[:10]
    if not td:
        return False, "未能確定最後交易日"
    if force:
        return True, "force-notify：強制重發"
    last = str(state.get("last_notified_trade_date") or "")[:10]
    if not last:
        return True, f"首次通知（{td}）"
    if td > last:
        return True, f"新交易日 {td}（上次已通知 {last}）"
    if td == last:
        return False, f"同一交易日 {td} 已通知"
    return False, f"交易日 {td} 早於上次已通知 {last}（假期／非交易日不重複）"


def select_new_signals(
    signals_for_date: Sequence[dict[str, Any]],
    state: dict[str, Any],
    *,
    force: bool = False,
) -> list[dict[str, Any]]:
    sigs = [
        dict(s)
        for s in (signals_for_date or [])
        if isinstance(s, dict) and s.get("code") and s.get("signal_date")
    ]
    if force:
        return sigs
    seen = {str(k) for k in (state.get("notified_signal_keys") or [])}
    return [s for s in sigs if signal_key(s) not in seen]


def prune_signal_keys(
    keys: Sequence[str], around_date: str, keep_days: int = NOTIFIED_KEY_KEEP_DAYS
) -> list[str]:
    ref = str(around_date or "")[:10]
    cutoff = ""
    try:
        d = datetime.strptime(ref, "%Y-%m-%d").date()
        cutoff = (d - timedelta(days=max(1, int(keep_days)))).isoformat()
    except Exception:
        cutoff = ""
    out: list[str] = []
    seen: set[str] = set()
    for k in keys:
        ks = str(k or "")
        if not ks or ks in seen:
            continue
        parts = ks.split("|")
        sig_date = parts[-1][:10] if len(parts) >= 3 else ""
        if cutoff and sig_date and sig_date < cutoff:
            continue
        seen.add(ks)
        out.append(ks)
    return out


def update_state_after_notify(
    state: dict[str, Any],
    trade_date: str,
    run_id: int | None,
    new_signals: Sequence[dict[str, Any]],
    *,
    notified_at: str | None = None,
) -> dict[str, Any]:
    st = dict(state)
    keys = list(st.get("notified_signal_keys") or [])
    key_set = set(str(k) for k in keys)
    for s in new_signals or []:
        k = signal_key(s)
        if k and k not in key_set:
            keys.append(k)
            key_set.add(k)
    st["version"] = STATE_VERSION
    st["last_notified_trade_date"] = str(trade_date)[:10]
    st["last_notified_run_id"] = run_id
    st["last_notified_at"] = notified_at or _now_utc()
    st["notified_signal_keys"] = prune_signal_keys(keys, str(trade_date)[:10])
    st["updated_at"] = notified_at or _now_utc()
    return st


# ---------------------------------------------------------------------------
# 掃描統計 / 歷史合併
# ---------------------------------------------------------------------------
def scan_stats_from_run(run: dict[str, Any] | None) -> dict[str, Any]:
    if not run:
        return {}
    counts: dict[str, int] = {}
    rid = run.get("id")
    if rid is not None:
        try:
            counts = db.candidate_status_counts(int(rid))
        except Exception:
            counts = {}
    stale = int(counts.get("stale", 0) or 0)
    # scan_candidates 嘅 'stale' 係由快取讀出再判定過舊（run_scan 計入 from_cache）
    cached = int(counts.get("cached", 0) or 0) + stale
    downloaded = int(counts.get("downloaded", 0) or 0)
    failed = int(counts.get("failed", 0) or 0)
    candidates = run.get("market_cap_matched_count")
    if candidates is None:
        candidates = cached + downloaded + failed + int(counts.get("pending", 0) or 0)
    return {
        "candidates": candidates,
        "cached": cached,
        "downloaded": downloaded,
        "failed": failed,
        "stale": stale,
        "scanned": run.get("scanned_count", 0),
        "signal_count": run.get("signal_count", 0),
    }


def merge_runs_history(
    history: Sequence[dict[str, Any]],
    new_runs: Sequence[dict[str, Any]],
    *,
    limit: int = RUNS_KEEP,
) -> list[dict[str, Any]]:
    by_key: dict[str, dict[str, Any]] = {}
    keys = (
        "id",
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
    for r in list(history or []) + list(new_runs or []):
        if not isinstance(r, dict):
            continue
        key = str(r.get("started_at") or "")
        if not key:
            continue
        item = {k: r.get(k) for k in keys}
        prev = by_key.get(key)
        if prev is None:
            by_key[key] = item
        else:
            # 新資料優先（例如同一 run 由 running → partial）
            merged = dict(prev)
            for k, v in item.items():
                if v is not None and v != "":
                    merged[k] = v
            by_key[key] = merged
    rows = sorted(by_key.values(), key=lambda r: str(r.get("started_at") or ""), reverse=True)
    return rows[: max(1, int(limit))]


def import_history_to_db(
    history: Sequence[dict[str, Any]], before_date: str = ""
) -> int:
    """將歷史訊號匯入 DB（主要係冷卻期用；日期 >= before_date 嘅唔匯入，留返今次掃描）。"""
    before = str(before_date or "")[:10]
    imported = 0
    for item in history or []:
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        sdate = str(item.get("signal_date") or "")[:10]
        if not code or not sdate:
            continue
        if before and sdate >= before:
            continue
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        rid = item.get("run_id")
        ok = db.insert_signal(
            {
                "run_id": rid if isinstance(rid, int) else 0,
                "strategy_id": item.get("strategy_id") or "breakout",
                "code": code,
                "name": item.get("name"),
                "signal_date": sdate,
                "market_cap_hkd": item.get("market_cap_hkd"),
                "close_price": item.get("close_price"),
                "breakout_level": details.get("breakout_level"),
                "breakout_pct": details.get("breakout_pct"),
                "volume": details.get("volume"),
                "avg_volume": details.get("avg_volume"),
                "volume_ratio": details.get("volume_ratio"),
                "range_pct": details.get("range_pct"),
                "consolidation_days": details.get("consolidation_days"),
                "reason_json": json.dumps(
                    {"summary": item.get("reason_summary") or ""}, ensure_ascii=False
                ),
                "metrics_json": json.dumps(details, ensure_ascii=False, default=str),
            }
        )
        if ok:
            imported += 1
    return imported


def prewarm_settings(settings: Settings, strategies: Sequence[Any]) -> Settings:
    """依啟用策略嘅 market_cap 條件擴大 prewarm 市值範圍（例：volume_stable 上限 50 億）。"""
    max_caps = [float(settings.max_market_cap_hkd or 0.0)]
    min_caps = [float(settings.min_market_cap_hkd or 0.0)]
    for st in strategies or []:
        if not getattr(st, "enabled", True):
            continue
        try:
            conds = st.active_conditions()
        except Exception:
            conds = getattr(st, "conditions", []) or []
        for c in conds:
            if getattr(c, "rule_type", "") != "market_cap":
                continue
            params = getattr(c, "params", {}) or {}
            try:
                lo = float(params.get("min") or 0.0)
            except Exception:
                lo = 0.0
            try:
                hi = float(params.get("max") or 0.0)
            except Exception:
                hi = 0.0
            min_caps.append(lo)
            if hi > 0:
                max_caps.append(hi)
    data = settings.to_dict()
    data["min_market_cap_hkd"] = max(0.0, min(min_caps))
    data["max_market_cap_hkd"] = max(max_caps)
    return Settings.from_dict(data)


# ---------------------------------------------------------------------------
# Lock
# ---------------------------------------------------------------------------
@contextmanager
def job_lock(path: Path | str, stale_after_sec: float = 3 * 3600) -> Iterator[Path]:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        try:
            if time.time() - p.stat().st_mtime > stale_after_sec:
                p.unlink()
        except Exception:
            pass
    fd_num: int | None = None
    try:
        fd_num = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd_num, f"{os.getpid()} {_now_utc()}".encode("ascii", errors="replace"))
    except FileExistsError:
        raise RuntimeError(f"另一個 daily_job 正在運行（lock：{p}）")
    finally:
        if fd_num is not None:
            try:
                os.close(fd_num)
            except Exception:
                pass
    try:
        yield p
    finally:
        try:
            p.unlink()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def _run_scan_step(
    settings: Settings,
    strategies: Sequence[Any],
    *,
    workers: int,
    trigger: str,
    skip_prewarm: bool,
    log: Callable[[str], None],
) -> tuple[dict[str, Any] | None, bool, str]:
    if not skip_prewarm:
        pw_settings = prewarm_settings(settings, strategies)
        log(
            f"[prewarm] 市值範圍 {pw_settings.min_market_cap_hkd / 1e8:.2f}–"
            f"{pw_settings.max_market_cap_hkd / 1e8:.2f} 億；workers={workers}"
        )
        try:
            pw = prewarm.run_prewarm(
                pw_settings,
                force=False,
                workers=max(1, int(workers)),
                log=lambda m: log("[prewarm] " + str(m)),
            )
            log(
                f"[prewarm] 完成：快取 {pw.get('cache', 0)}、新下載 {pw.get('downloaded', 0)}、"
                f"失敗 {pw.get('failed', 0)}"
            )
        except Exception as exc:
            log(f"[warn] prewarm 失敗（繼續 run_scan）：{type(exc).__name__}: {exc}")
    try:
        log(f"[scan] 開始掃描（trigger={trigger}）")
        result = run_scan(settings, trigger_type=trigger)
        log("[scan] " + str(result.get("message") or result.get("error") or ""))
        if result.get("error") or result.get("status") == "failed":
            return result, True, str(result.get("error") or result.get("message") or "掃描失敗")
        return result, False, ""
    except Exception as exc:
        log(f"[scan] 例外：{type(exc).__name__}: {exc}")
        traceback.print_exc()
        return None, True, f"{type(exc).__name__}: {exc}"


def run_daily_job(
    args: argparse.Namespace,
    *,
    log: Callable[[str], None] = print,
) -> int:
    # ---- 只測試 Telegram ----
    if getattr(args, "test_send", False):
        res = notify.send_test()
        if res.ok:
            log(f"✅ Telegram 測試訊息已發送（{res.sent_chunks} 段）")
            return 0
        log("❌ Telegram 測試失敗：" + str(res.error or "未知錯誤"))
        return 2

    state_path = Path(getattr(args, "state_path", None) or STATE_PATH)
    history_path = Path(getattr(args, "history_path", None) or HISTORY_PATH)
    runs_path = Path(getattr(args, "runs_path", None) or RUNS_HISTORY_PATH)
    docs_dir = Path(getattr(args, "docs_dir", None) or DOCS_DIR)

    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run and str(os.getenv("HKLC_DRY_RUN") or "").strip().lower() in ("1", "true", "yes", "on"):
        dry_run = True
    force_notify = bool(getattr(args, "force_notify", False))
    if not force_notify and str(os.getenv("HKLC_FORCE_NOTIFY") or "").strip().lower() in ("1", "true", "yes", "on"):
        force_notify = True
    skip_prewarm = bool(getattr(args, "skip_prewarm", False))
    if not skip_prewarm and str(os.getenv("HKLC_SKIP_PREWARM") or "").strip().lower() in ("1", "true", "yes", "on"):
        skip_prewarm = True
    skip_scan = bool(getattr(args, "skip_scan", False))
    workers = max(1, int(getattr(args, "workers", 4) or 4))

    trigger = str(getattr(args, "trigger", None) or "").strip()
    if not trigger:
        trigger = str(os.getenv("GITHUB_EVENT_NAME") or "scheduled").strip() or "scheduled"
    if trigger == "workflow_dispatch":
        trigger = "manual"

    dashboard_url = str(
        getattr(args, "dashboard_url", None) or os.getenv("HKLC_DASHBOARD_URL", "") or ""
    ).strip()

    # ---- 載入設定 / 規則 / 狀態 ----
    settings = db.get_settings()
    try:
        rules_service.ensure_rules(settings=settings)
    except Exception as exc:
        log(f"[warn] ensure_rules 失敗：{exc}")
    all_strategies = rules_service.load_strategies()
    strategies = [s for s in all_strategies if s.enabled]
    strategy_names = {s.id: (s.name or s.id) for s in all_strategies}

    state = load_state(state_path)
    history = load_history(history_path)
    runs_history = load_runs_history(runs_path)

    if not history:
        try:
            db_rows = db.list_signals(limit=100000)
            seeded = [format_signal_row(r, strategy_names) for r in db_rows]
            history = merge_signal_history([], seeded, keep_days=HISTORY_KEEP_DAYS)
            log(f"[seed] 由 DB 建立訊號歷史 {len(history)} 筆")
        except Exception as exc:
            log(f"[warn] 建立訊號歷史失敗：{exc}")
    if not runs_history:
        try:
            runs_history = merge_runs_history([], db.list_runs(limit=RUNS_KEEP), limit=RUNS_KEEP)
            log(f"[seed] 由 DB 建立掃描紀錄 {len(runs_history)} 筆")
        except Exception:
            runs_history = []

    expected_date = ""
    try:
        expected_date = fd.latest_completed_trade_date(settings) or ""
    except Exception:
        expected_date = ""
    try:
        imported = import_history_to_db(history, expected_date)
        if imported:
            log(f"[history] 匯入歷史訊號 {imported} 筆（冷卻期用）")
    except Exception as exc:
        log(f"[warn] 匯入歷史訊號失敗：{exc}")

    # ---- prewarm + scan ----
    scan_result: dict[str, Any] | None = None
    scan_failed = False
    scan_error = ""
    if not skip_scan:
        scan_result, scan_failed, scan_error = _run_scan_step(
            settings,
            strategies,
            workers=workers,
            trigger=trigger,
            skip_prewarm=skip_prewarm,
            log=log,
        )
    else:
        log("[scan] --skip-scan：使用現有 DB／訊號歷史")

    # ---- 最新交易日 ----
    trade_date = expected_date
    if not trade_date:
        try:
            trade_date = fd.latest_completed_trade_date(settings) or ""
        except Exception:
            trade_date = ""
    if not trade_date:
        dates = [str(h.get("signal_date") or "")[:10] for h in history if h.get("signal_date")]
        trade_date = max(dates) if dates else datetime.now(HKT).strftime("%Y-%m-%d")

    # ---- 合併 DB 掃描紀錄入 runs_history ----
    db_runs: list[dict[str, Any]] = []
    try:
        db_runs = db.list_runs(limit=RUNS_KEEP)
    except Exception:
        db_runs = []
    runs_history = merge_runs_history(runs_history, db_runs, limit=RUNS_KEEP)

    current_run: dict[str, Any] | None = None
    if scan_result and scan_result.get("run_id") is not None:
        rid = scan_result.get("run_id")
        current_run = next((r for r in db_runs if r.get("id") == rid), None)
        if current_run is None:
            try:
                current_run = db.get_latest_run()
            except Exception:
                current_run = None
    if current_run is None:
        try:
            current_run = db.get_latest_run()
        except Exception:
            current_run = None
    if current_run is None and runs_history:
        current_run = runs_history[0]

    # ---- 掃描失敗：通知錯誤 + 仍然匯出舊資料 ----
    if scan_failed:
        msg = notify.build_failure_message(trade_date, scan_error, dashboard_url)
        log("[notify] 掃描失敗通知：")
        log(msg)
        if not dry_run:
            res = notify.get_notifier().send(msg)
            status = "sent" if res.ok else "failed"
            try:
                db.add_notification_log(
                    trade_date or None,
                    (scan_result or {}).get("run_id"),
                    "telegram",
                    status,
                    res.error,
                    msg,
                )
            except Exception:
                pass
            if not res.ok:
                log("[notify] 錯誤通知發送失敗：" + str(res.error))
        state = dict(state)
        state["last_scan_date"] = trade_date
        if current_run:
            state["last_scan_status"] = current_run.get("status")
            state["last_scan_message"] = current_run.get("message")
        state["updated_at"] = _now_utc()
        if not dry_run:
            save_state(state, state_path)
        save_runs_history(runs_history, runs_path)
        _export(
            docs_dir=docs_dir,
            history=history,
            runs_history=runs_history,
            settings=settings,
            trade_date=trade_date,
            dashboard_url=dashboard_url,
            current_run=current_run,
            errors=_latest_errors(scan_result, current_run, allow_db=not skip_scan),
            log=log,
        )
        return 1

    # ---- 今個交易日訊號 ----
    today_rows: list[dict[str, Any]] = []
    if skip_scan:
        today_rows = [
            dict(h)
            for h in history
            if str(h.get("signal_date") or "")[:10] == trade_date[:10]
        ]
    else:
        try:
            raw_rows = db.list_signals_by_date(trade_date)
            today_rows = [format_signal_row(r, strategy_names) for r in raw_rows]
        except Exception as exc:
            log(f"[warn] 讀取當日訊號失敗：{exc}")
            today_rows = [
                dict(h)
                for h in history
                if str(h.get("signal_date") or "")[:10] == trade_date[:10]
            ]

    history = merge_signal_history(
        history, today_rows, keep_days=HISTORY_KEEP_DAYS, as_of=trade_date
    )

    # ---- 通知去重 + 發送 ----
    should_send, reason = decide_notification(trade_date, state, force=force_notify)
    new_signals = select_new_signals(today_rows, state, force=force_notify)
    stats = scan_stats_from_run(current_run)
    if current_run is not None:
        stats.setdefault("signal_count", current_run.get("signal_count"))
    msg = notify.build_daily_message(trade_date, stats, new_signals, dashboard_url=dashboard_url) if should_send else ""

    notify_status = "skipped"
    notify_error: str | None = None
    if should_send:
        if dry_run:
            notify_status = "dry_run"
            log("===== DRY RUN：Telegram 訊息預覽（唔會發送）=====")
            log(msg)
            log("===== 完（唔會更新 data/state.json）=====")
        else:
            res = notify.get_notifier().send(msg)
            if res.ok:
                notify_status = "sent"
                state = update_state_after_notify(
                    state, trade_date, (current_run or {}).get("id"), new_signals
                )
                log(f"[notify] 已發送 Telegram（{res.sent_chunks} 段，{len(new_signals)} 個新訊號）")
            else:
                notify_status = "failed"
                notify_error = res.error
                log("[notify] 發送失敗：" + str(res.error))
            try:
                db.add_notification_log(
                    trade_date,
                    (current_run or {}).get("id"),
                    "telegram",
                    notify_status,
                    notify_error,
                    msg,
                )
            except Exception:
                pass
    else:
        log(f"[notify] 跳過發送：{reason}")
        if not dry_run:
            try:
                db.add_notification_log(
                    trade_date,
                    (current_run or {}).get("id"),
                    "telegram",
                    "skipped",
                    reason,
                    None,
                )
            except Exception:
                pass

    # ---- 更新 state（last_scan 每次都更新；last_notified 只喺發送成功後）----
    state = dict(state)
    state["last_scan_date"] = trade_date
    if current_run is not None:
        state["last_scan_status"] = current_run.get("status")
        state["last_scan_message"] = current_run.get("message")
    if not dry_run:
        state["updated_at"] = _now_utc()
        save_state(state, state_path)
        save_history(history, history_path)
        save_runs_history(runs_history, runs_path)
    else:
        # dry-run 仍寫出歷史／文件方便本機驗證，但唔改 state.json
        save_history(history, history_path)
        save_runs_history(runs_history, runs_path)

    # ---- 靜態匯出 ----
    _export(
        docs_dir=docs_dir,
        history=history,
        runs_history=runs_history,
        settings=settings,
        trade_date=trade_date,
        dashboard_url=dashboard_url,
        current_run=current_run,
        errors=_latest_errors(scan_result, current_run, allow_db=not skip_scan),
        log=log,
    )

    if notify_status == "failed":
        return 2
    return 0


def _latest_errors(
    scan_result: dict[str, Any] | None,
    current_run: dict[str, Any] | None,
    *,
    allow_db: bool = True,
) -> list[dict[str, Any]]:
    if not allow_db:
        return []
    try:
        rid = None
        if scan_result and scan_result.get("run_id") is not None:
            rid = int(scan_result["run_id"])
        elif current_run and current_run.get("id") is not None:
            # 確認呢個 run 真係存在於本機 DB（避免 CI fresh DB 撞 id）
            latest = db.get_latest_run()
            if latest and str(latest.get("started_at")) == str(current_run.get("started_at")):
                rid = int(latest["id"])
        if rid is None:
            return []
        return db.get_run_errors(rid, limit=100)
    except Exception:
        return []


def _export(
    *,
    docs_dir: Path,
    history: Sequence[dict[str, Any]],
    runs_history: Sequence[dict[str, Any]],
    settings: Settings,
    trade_date: str,
    dashboard_url: str,
    current_run: dict[str, Any] | None,
    errors: Sequence[dict[str, Any]],
    log: Callable[[str], None],
) -> None:
    try:
        rules_payload = rules_service.get_rules_payload()
    except Exception as exc:
        log(f"[warn] 讀取規則 payload 失敗：{exc}")
        rules_payload = None
    try:
        health = fd.health_info(settings)
        cache_stats = health.get("cache") or {}
    except Exception:
        cache_stats = {}
    settings_out = {
        k: getattr(settings, k, None)
        for k in (
            "data_source_order",
            "market",
            "mainboard_only",
            "min_market_cap_hkd",
            "max_market_cap_hkd",
            "min_avg_turnover_hkd",
            "min_price_hkd",
            "history_years",
            "max_candidates_per_scan",
            "kline_batch_pause_sec",
            "auto_scan_enabled",
            "scan_hour",
            "scan_minute",
            "timezone",
        )
    }
    meta: dict[str, Any] = {
        "latest_trade_date": trade_date,
        "dashboard_url": dashboard_url,
        "github_repo": os.getenv("GITHUB_REPOSITORY", ""),
        "generated_by": "backend/daily_job.py",
        "source_order": settings.data_source_order,
        "cache": cache_stats,
        "settings": settings_out,
    }
    try:
        info = export_static.export_site(
            docs_dir,
            signals=history,
            runs=runs_history,
            rules_payload=rules_payload,
            meta=meta,
            latest_errors=errors,
            cache_dir=CACHE_DIR,
            settings=settings,
        )
        kl = info.get("klines") or {}
        log(
            f"[export] 靜態匯出完成：{docs_dir}（訊號 {info.get('signals_count')}、"
            f"掃描紀錄 {info.get('runs_count')}、日線檔 {kl.get('written', 0)}）"
        )
    except Exception as exc:
        log(f"[warn] 靜態匯出失敗：{type(exc).__name__}: {exc}")
        traceback.print_exc()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="港股低市值監察每日 job：prewarm → scan → Telegram → 靜態 Dashboard 匯出"
    )
    p.add_argument("--dry-run", action="store_true", help="唔發送 Telegram、唔更新 state.json（仍會掃描／匯出）")
    p.add_argument("--force-notify", action="store_true", help="同一交易日已通知都強制再發（包含當日全部訊號）")
    p.add_argument("--skip-prewarm", action="store_true", help="跳過 prewarm")
    p.add_argument("--skip-scan", action="store_true", help="跳過 prewarm／掃描，只用現有 DB／歷史匯出及通知")
    p.add_argument("--test-send", action="store_true", help="只發送 Telegram 測試訊息")
    p.add_argument("--workers", type=int, default=4, help="prewarm 並行線程數（預設 4）")
    p.add_argument("--trigger", default=None, help="掃描 trigger_type（預設：GitHub 用 event name，其餘 scheduled）")
    p.add_argument("--dashboard-url", default=None, help="Dashboard 連結（預設環境變數 HKLC_DASHBOARD_URL）")
    p.add_argument("--state-path", default=str(STATE_PATH))
    p.add_argument("--history-path", default=str(HISTORY_PATH))
    p.add_argument("--runs-path", default=str(RUNS_HISTORY_PATH))
    p.add_argument("--docs-dir", default=str(DOCS_DIR))
    p.add_argument("--no-lock", action="store_true", help="唔使用 lock 檔（測試用）")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.test_send or args.no_lock:
        return run_daily_job(args)
    lock_path = Path(args.history_path).parent / ".daily_job.lock"
    try:
        with job_lock(lock_path):
            return run_daily_job(args)
    except RuntimeError as exc:
        print(f"[error] {exc}")
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
