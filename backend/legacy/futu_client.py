from __future__ import annotations

import math
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import pandas as pd

from config import Settings

try:
    from futu import (
        AuType,
        KL_FIELD,
        KLType,
        Market,
        OpenQuoteContext,
        RET_OK,
        SecurityType,
        SubType,
        TradeDateMarket,
    )

    FUTU_IMPORT_ERROR = None
except Exception as exc:  # pragma: no cover - runtime dependency
    AuType = KL_FIELD = KLType = Market = OpenQuoteContext = RET_OK = SecurityType = SubType = TradeDateMarket = None  # type: ignore
    FUTU_IMPORT_ERROR = exc


HKT = timezone(timedelta(hours=8))


class QuotaExceededError(RuntimeError):
    """Futu 歷史 K 線 7 日額度用完。"""


class RateLimitError(RuntimeError):
    """Futu API 限頻（每 30 秒最多 60 次）。"""


def _is_rate_limit_msg(msg: str) -> bool:
    low = (msg or "").lower()
    return ("频率太高" in msg) or ("rate limit" in low) or ("too many" in low) or ("频繁" in msg)


def _is_quota_msg(msg: str) -> bool:
    low = (msg or "").lower()
    return ("额度" in msg) or ("quota" in low) or ("已用完" in msg) or ("超过" in msg and "K线" in msg)


@dataclass
class UniverseStock:
    code: str
    name: str = ""
    lot_size: int = 0
    exchange_type: str = ""
    security_type: Any = None


def check_futu_installed() -> None:
    if FUTU_IMPORT_ERROR is not None:
        raise RuntimeError(f"尚未安裝 futu-api：{FUTU_IMPORT_ERROR}")


def opend_running(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def assert_opend_running(settings: Settings) -> None:
    check_futu_installed()
    if not opend_running(settings.futu_host, settings.futu_port):
        raise RuntimeError(
            f"無法連接 Futu OpenD {settings.futu_host}:{settings.futu_port}；請先啟動 OpenD。"
        )


def chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def safe_str(val: Any) -> str:
    if val is None:
        return ""
    try:
        if pd.isna(val):
            return ""
    except Exception:
        pass
    return str(val).strip()


def safe_float(val: Any) -> float | None:
    try:
        if val is None or pd.isna(val):
            return None
        return float(val)
    except Exception:
        return None


def retry_call(fn: Callable[[], Any], attempts: int = 4, pause: float = 2.0) -> Any:
    """重試；Futu 限頻錯誤（每30秒最多60次）需要等耐啲。"""
    last: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            return fn()
        except Exception as exc:
            last = exc
            msg = str(exc)
            is_rate_limit = ("频率太高" in msg) or ("rate limit" in msg.lower()) or ("too many" in msg.lower())
            if i + 1 < attempts:
                time.sleep((15.0 if is_rate_limit else pause) * (i + 1))
    raise last if last else RuntimeError("retry failed")


def get_stock_basicinfo(ctx: Any, settings: Settings) -> list[UniverseStock]:
    check_futu_installed()
    market = getattr(Market, "HK", None)
    if market is None:
        raise RuntimeError("目前 futu-api 不支援 Market.HK")

    stocks: list[UniverseStock] = []

    # 只抓正股（SecurityType.STOCK）；牛熊證/窩輪/ETF 一律排除
    ret, data = retry_call(lambda: ctx.get_stock_basicinfo(market, SecurityType.STOCK))
    if ret != RET_OK:
        raise RuntimeError(f"get_stock_basicinfo 失敗：{data}")
    if data is not None and not getattr(data, "empty", True):
        for _, row in data.iterrows():
            code = safe_str(row.get("code"))
            if not code:
                continue
            exchange_type = safe_str(row.get("exchange_type"))
            # 只保留香港主板
            if settings.mainboard_only and exchange_type != "HK_MAINBOARD":
                continue
            # 排除已除牌
            delisting = row.get("delisting")
            if isinstance(delisting, (bool,)) and delisting:
                continue
            # Futu basicinfo 的欄位名稱在不同版本可能是 name / base_name
            raw_name = row.get("name")
            if raw_name is None or (isinstance(raw_name, float) and pd.isna(raw_name)):
                raw_name = row.get("base_name")
            stocks.append(
                UniverseStock(
                    code=code,
                    name=safe_str(raw_name),
                    lot_size=int(safe_float(row.get("lot_size")) or 0),
                    exchange_type=exchange_type,
                    security_type=SecurityType.STOCK,
                )
            )

    # de-dup preserving order
    seen: set[str] = set()
    unique: list[UniverseStock] = []
    for s in stocks:
        if s.code not in seen:
            seen.add(s.code)
            unique.append(s)
    return unique


def get_market_snapshots(
    ctx: Any, codes: list[str], settings: Settings, on_progress: Callable[[int, int], None] | None = None
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str]]]:
    """Return (snapshot_by_code, errors)."""
    check_futu_installed()
    out: dict[str, dict[str, Any]] = {}
    errors: list[tuple[str, str]] = []
    batch_size = settings.snapshot_batch_size
    total = len(codes)
    done = 0

    for batch_idx, batch in enumerate(chunks(codes, batch_size)):
        # Futu market snapshot 限制大約每 30 秒 60 次；保持保守節奏
        if batch_idx > 0 and settings.snapshot_batch_pause_sec > 0:
            time.sleep(settings.snapshot_batch_pause_sec)
        try:
            ret, data = retry_call(lambda b=batch: ctx.get_market_snapshot(b))
            if ret != RET_OK:
                msg = f"get_market_snapshot 失敗：{data}"
                errors.extend((c, msg) for c in batch)
            else:
                if data is not None and not getattr(data, "empty", True):
                    for _, row in data.iterrows():
                        code = safe_str(row.get("code"))
                        if not code:
                            continue
                        item = dict(row)
                        # 統一欄位別名，兼容不同 Futu 版本
                        if item.get("last_price") is None:
                            item["last_price"] = item.get("price") or item.get("cur_price") or item.get("last")
                        if item.get("turnover") is None:
                            item["turnover"] = item.get("turnover_val") or item.get("trade_val")
                        out[code] = item
                missing = [c for c in batch if c not in out]
                if missing:
                    errors.extend((c, "snapshot 無返回") for c in missing)
        except Exception as exc:
            errors.extend((c, str(exc)) for c in batch)

        done += len(batch)
        if on_progress:
            on_progress(done, total)
        # 節奏已喺每個 batch 開始前處理，避免重複等待

    return out, errors


def market_cap_from_snapshot(row: dict[str, Any]) -> float | None:
    """Prefer Futu snapshot market cap; fallback to price * shares."""
    for key in ("market_val", "market_cap", "total_market_val", "total_market_value"):
        val = safe_float(row.get(key))
        if val and val > 0:
            return val

    price = safe_float(row.get("last_price"))
    if price and price > 0:
        for shares_key in ("issued_shares", "total_shares", "shares_outstanding"):
            shares = safe_float(row.get(shares_key))
            if shares and shares > 0:
                return price * shares
    return None


def circ_market_cap_from_snapshot(row: dict[str, Any]) -> float | None:
    for key in ("circular_market_val", "circ_market_val", "float_market_val"):
        val = safe_float(row.get(key))
        if val and val > 0:
            return val
    price = safe_float(row.get("last_price"))
    if price and price > 0:
        shares = safe_float(row.get("outstanding_shares"))
        if shares and shares > 0:
            return price * shares
    return None


def fetch_history_kline(
    ctx: Any,
    code: str,
    settings: Settings,
    start: str | None = None,
    end: str | None = None,
) -> pd.DataFrame:
    """Fetch daily QFQ kline (3 years by default), with pagination support.

    重要：Futu 歷史 K 線有 7 日額度限制；遇到限頻會等 30 秒再試，
    額度用完會 raise QuotaExceededError，交由 scanner 停止並保留進度。
    """
    check_futu_installed()
    if end is None:
        end = datetime.now().strftime("%Y-%m-%d")
    if start is None:
        start = (datetime.now() - timedelta(days=365 * settings.history_years)).strftime("%Y-%m-%d")

    all_frames: list[pd.DataFrame] = []
    page_req_key = None
    while True:
        max_attempts = 3
        last_msg = ""
        for attempt in range(max_attempts):
            ret, data, page_req_key = ctx.request_history_kline(
                code=code,
                start=start,
                end=end,
                ktype=KLType.K_DAY,
                autype=AuType.QFQ,
                fields=[
                    KL_FIELD.DATE_TIME,
                    KL_FIELD.OPEN,
                    KL_FIELD.CLOSE,
                    KL_FIELD.HIGH,
                    KL_FIELD.LOW,
                    KL_FIELD.TRADE_VOL,
                    KL_FIELD.TRADE_VAL,
                    KL_FIELD.CHANGE_RATE,
                ],
                max_count=1000,
                page_req_key=page_req_key,
            )
            if ret == RET_OK:
                break
            last_msg = str(data)
            if _is_rate_limit_msg(last_msg):
                # Futu 限頻：每 30 秒最多 60 次
                if attempt + 1 < max_attempts:
                    time.sleep(30.0)
                    continue
                raise RateLimitError(f"request_history_kline 限頻：{last_msg}")
            if _is_quota_msg(last_msg):
                raise QuotaExceededError(f"Futu 歷史 K 線額度不足：{last_msg}")
            raise RuntimeError(f"request_history_kline 失敗：{last_msg}")
        else:
            raise RuntimeError(f"request_history_kline 失敗：{last_msg}")

        if data is not None and not getattr(data, "empty", True):
            all_frames.append(data.copy())
        if page_req_key is None:
            break

    if not all_frames:
        return pd.DataFrame()
    df = pd.concat(all_frames, ignore_index=True)
    if "time_key" in df.columns:
        df["date"] = pd.to_datetime(df["time_key"], errors="coerce").dt.strftime("%Y-%m-%d")
    return df


def get_history_quota(ctx: Any) -> dict[str, Any]:
    """回傳 Futu 歷史 K 線 7 日額度：used / remaining / total。"""
    check_futu_installed()
    ret, data = ctx.get_history_kl_quota(get_detail=False)
    if ret != RET_OK:
        raise RuntimeError(f"get_history_kl_quota 失敗：{data}")
    try:
        used, remain, _detail = data
        used_i = int(used)
        remain_i = int(remain)
        return {"used": used_i, "remaining": remain_i, "total": used_i + remain_i}
    except Exception as exc:
        raise RuntimeError(f"get_history_kl_quota 回傳格式異常：{data} ({exc})")


def latest_completed_trade_date(ctx: Any) -> str | None:
    """最近一個已收市嘅港股交易日（HKT 16:10 後計當日，否則計上一交易日）。"""
    try:
        now_hkt = datetime.now(HKT)
        today = now_hkt.strftime("%Y-%m-%d")
        start = (now_hkt.date() - timedelta(days=20)).strftime("%Y-%m-%d")
        ret, data = ctx.request_trading_days(
            market=TradeDateMarket.HK, start=start, end=today
        )
        if ret != RET_OK or not isinstance(data, list) or not data:
            return None
        days = sorted(
            str(item.get("time", "")).strip()
            for item in data
            if isinstance(item, dict) and str(item.get("time", "")).strip()
        )
        if not days:
            return None
        minutes_now = now_hkt.hour * 60 + now_hkt.minute
        if minutes_now >= 16 * 60 + 10 and today in days:
            return today
        earlier = [d for d in days if d < today]
        return earlier[-1] if earlier else None
    except Exception:
        return None


def cache_path_for(code: str, cache_dir: Any) -> Path:
    safe_code = code.replace(".", "_").replace(":", "_")
    return Path(cache_dir) / f"{safe_code}_3y.csv"


def load_cached_kline(
    code: str, cache_dir: Any, expected_last_date: str | None = None
) -> pd.DataFrame | None:
    """讀取本機 3 年日線快取；如指定 expected_last_date，太舊就當作無效。"""
    path = cache_path_for(code, cache_dir)
    if not path.exists():
        return None
    try:
        df = pd.read_csv(path, encoding="utf-8-sig")
    except Exception:
        return None
    if df is None or df.empty:
        return None
    if "date" not in df.columns:
        if "time_key" in df.columns:
            df["date"] = pd.to_datetime(df["time_key"], errors="coerce").dt.strftime("%Y-%m-%d")
        else:
            return None
    df["date"] = df["date"].astype(str)
    last_date = df["date"].max()
    if not last_date or last_date == "nan":
        return None
    if expected_last_date and last_date < expected_last_date:
        return None
    return df


def save_kline_cache(code: str, df: pd.DataFrame, cache_dir: Any) -> str:
    path = cache_path_for(code, cache_dir)
    out = df.copy()
    out.to_csv(path, index=False, encoding="utf-8-sig")
    return str(path)
