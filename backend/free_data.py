# -*- coding: utf-8 -*-
"""
免費港股數據層（取代 Futu OpenD / Futu 歷史 K 線額度）——技術源自 skill `hk-stock-daily-data`。

架構
----
1. 主板正股名單：HKEX 官方每日「ListOfSecurities.xlsx」
   - 只留 Category=Equity、Sub-Category="Equity Securities (Main Board)"、Trading Currency=HKD
   - 剔除 029xx 臨時／舊股／供股權代碼
   - 名單下載後快取 8 小時；離線時用最後一次成功名單
2. 即時行情／市值快照：騰訊 qt.gtimg.cn/q=hk00021,hk00022,...
   - 每批最多 60 隻；GBK 解碼；欄位：最新價 [3]、成交額 [37]、流通市值(億) [44]、總市值(億) [45]、每手 [60] 等
3. 日線 OHLCV（前復權 qfq）：
   - 主來源：東方財富 push2his kline（curl_cffi impersonate="chrome"）
   - 備援：騰訊原始日線（web.ifzq.gtimg.cn kline/kline）OHLCV × 新浪 qfq 因子
     （AKShare stock_hk_daily(adjust="qfq-factor")；factor 為字串要轉 float，merge_asof 向後填）
   - 斷路器：東方財富連續失敗 N 隻即停用，餘下全部走備援（避免被限流後逐隻白等）
   - 騰訊 fqkline 的 qfq 對港股實測無效；新浪原始日線偶有壞 OHLC → 所以用騰訊原始線 × 新浪因子
   - 騰訊 day 每行欄位順序是 [日期, 開, 收, 高, 低, 成交量]（不是 OHLC）
4. 快取格式（與舊 Futu cache 兼容）：
   code,name,time_key,open,close,high,low,volume,turnover,change_rate,date,amount,amplitude,change,source
   - 注意：此處 `turnover` 沿用舊 Futu cache 語意 = 成交額（港元），等於 `amount`
   - `change_rate` = 漲跌幅 %；`source` ∈ eastmoney_qfq / tencent_sina_qfq / futu_legacy
   - 新免費來源預設不抓成交額（OHLCV 已足夠突破篩選）；如 settings.fetch_amount=True 才額外抓新浪 amount
   - 舊 Futu cache 可照讀：自動補 amount/amplitude/change/source，無需重新下載
"""
from __future__ import annotations

import io
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import pandas as pd
from curl_cffi import requests as cffi_requests

from config import CACHE_DIR, DATA_DIR, Settings

HKT = timezone(timedelta(hours=8))
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
EM_API = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
EM_HEADERS = {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}
TENCENT_KLINE_API = "https://web.ifzq.gtimg.cn/appstock/app/kline/kline"
TENCENT_QT_API = "https://qt.gtimg.cn/q="
SINA_QFQ_FACTOR_URL = "https://finance.sina.com.cn/stock/hkstock/{}/qfq.js"
HKEX_LIST_URL = "https://www.hkex.com.hk/eng/services/trading/securities/securitieslists/ListOfSecurities.xlsx"
HKEX_REFERER = "https://www.hkex.com.hk/Services/Trading/Securities/Securities-Lists?sc_lang=en"

HKEX_XLSX_PATH = DATA_DIR / "reference" / "ListOfSecurities.xlsx"
HKEX_PARSED_PATH = DATA_DIR / "universe_hkex_main_board.csv"
CACHE_STATS_PATH = DATA_DIR / "cache_stats.json"

CACHE_COLS = [
    "code", "name", "time_key", "open", "close", "high", "low", "volume",
    "turnover", "change_rate", "date", "amount", "amplitude", "change", "source",
]

_AK_LOCK = threading.RLock()
_AK_MODULE: Any = None
_LAST_DATE_LOCK = threading.Lock()
_LAST_DATE_CACHE: dict[str, Any] = {"key": None, "ts": 0.0, "value": None}


# ==========================================================================
# 代碼 / 小工具
# ==========================================================================
def code_to_5(code: Any) -> str:
    """'HK.00021' / '00021' / 21 → '00021'。"""
    digits = re.sub(r"\D", "", str(code or ""))
    if not digits or len(digits) > 5:
        raise ValueError(f"無效港股代碼：{code!r}")
    return digits.zfill(5)


def code_to_hk(code: Any) -> str:
    """'00021' / 'HK.00021' / 21 → 'HK.00021'。"""
    return f"HK.{code_to_5(code)}"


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
        f = float(val)
        return f if f == f else None  # NaN 檢查
    except Exception:
        return None


def _num(val: Any) -> float | None:
    s = safe_str(val).replace(",", "")
    if s in ("", "-", "--", "N/A", "nan", "None"):
        return None
    try:
        return float(s)
    except Exception:
        return None


def chunks(items: list[Any], size: int) -> Iterable[list[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _akshare():
    """延遲載入 akshare（首次 import 較慢）。"""
    global _AK_MODULE
    if _AK_MODULE is None:
        with _AK_LOCK:
            if _AK_MODULE is None:
                import akshare as ak  # type: ignore

                _AK_MODULE = ak
    return _AK_MODULE


# ==========================================================================
# 1) HKEX 官方主板正股名單
# ==========================================================================
@dataclass
class UniverseStock:
    code: str
    name: str = ""
    lot_size: int = 0
    exchange_type: str = "HK_MAINBOARD"
    security_type: str = "STOCK"


def _parse_hkex_excel(content: bytes) -> pd.DataFrame:
    raw = pd.read_excel(io.BytesIO(content), sheet_name="ListOfSecurities", header=2, dtype=str)
    raw = raw.dropna(subset=["Stock Code"])
    raw["code"] = (
        raw["Stock Code"].astype(str).str.replace(r"\.0$", "", regex=True).str.strip().str.zfill(5)
    )
    sub = raw["Sub-Category"].astype(str).str.strip()
    cur = raw["Trading Currency"].astype(str).str.strip().str.upper()
    mb = raw[(sub == "Equity Securities (Main Board)") & (cur == "HKD")].copy()
    # 029xx：舊股／供股權／臨時買賣代碼（例：STAR SHINE-OLD、ARTGO HOLD RTS）
    mb = mb[~mb["code"].str.startswith("029")]
    if len(mb) < 1500:
        raise RuntimeError(f"HKEX 主板名單數量異常（{len(mb)}），放棄使用")
    lots = (
        mb["Board Lot"].astype(str).str.replace(",", "", regex=False).str.strip()
        if "Board Lot" in mb.columns
        else pd.Series("", index=mb.index)
    )
    out = pd.DataFrame(
        {
            "code": mb["code"].to_numpy(),
            "name_en": mb["Name of Securities"].astype(str).str.strip().to_numpy(),
            "board_lot": pd.to_numeric(lots, errors="coerce").fillna(0).astype(int).to_numpy(),
            "isin": mb["ISIN"].astype(str).str.strip().to_numpy() if "ISIN" in mb.columns else "",
        }
    )
    return out.drop_duplicates("code").sort_values("code").reset_index(drop=True)


def _download_hkex_excel(timeout: int = 60) -> bytes:
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            r = cffi_requests.get(
                HKEX_LIST_URL,
                impersonate="chrome",
                timeout=timeout,
                headers={"User-Agent": UA, "Referer": HKEX_REFERER},
            )
            r.raise_for_status()
            if len(r.content) > 10000 and r.content[:2] == b"PK":  # xlsx zip magic
                return r.content
            raise ValueError(f"HKEX 回應非 xlsx（status={r.status_code}, len={len(r.content)}）")
        except Exception as exc:
            last_err = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"下載 HKEX 證券名單失敗：{type(last_err).__name__}: {last_err}")


def load_hk_main_board(force_refresh: bool = False, max_age_hours: float = 8.0) -> pd.DataFrame:
    """回傳 HKEX 主板正股名單 DataFrame[code, name_en, board_lot, isin]；有本機快取，離線可重用。"""
    HKEX_PARSED_PATH.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    fresh_enough = (
        HKEX_PARSED_PATH.exists()
        and (now - HKEX_PARSED_PATH.stat().st_mtime) < max_age_hours * 3600
    )
    if fresh_enough and not force_refresh:
        try:
            cached = pd.read_csv(HKEX_PARSED_PATH, dtype={"code": str, "name_en": str})
            if len(cached) >= 1500:
                cached["code"] = cached["code"].astype(str).str.zfill(5)
                return cached
        except Exception:
            pass

    try:
        content = _download_hkex_excel()
        parsed = _parse_hkex_excel(content)
        HKEX_XLSX_PATH.parent.mkdir(parents=True, exist_ok=True)
        HKEX_XLSX_PATH.write_bytes(content)
        parsed.to_csv(HKEX_PARSED_PATH, index=False, encoding="utf-8-sig")
        return parsed
    except Exception as exc:
        # 網絡失敗 → 用最後一次成功名單
        if HKEX_PARSED_PATH.exists():
            try:
                cached = pd.read_csv(HKEX_PARSED_PATH, dtype={"code": str, "name_en": str})
                if len(cached) >= 1500:
                    cached["code"] = cached["code"].astype(str).str.zfill(5)
                    print(f"⚠ HKEX 名單更新失敗（{exc}），改用本機快取名單 {len(cached)} 隻")
                    return cached
            except Exception:
                pass
        raise RuntimeError(f"無法取得 HKEX 主板名單：{exc}") from exc


# ==========================================================================
# 2) 騰訊即時行情／市值快照（qt.gtimg.cn）
# ==========================================================================
def fetch_tencent_quotes(
    codes: list[str],
    settings: Settings | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str]]]:
    """批次抓騰訊行情（GBK）。回傳 (snapshots_by_hk_code, errors)。"""
    batch_size = int(getattr(settings, "quote_batch_size", 60) or 60)
    pause = float(getattr(settings, "quote_batch_pause_sec", 0.15) or 0.0)
    out: dict[str, dict[str, Any]] = {}
    errors: list[tuple[str, str]] = []
    total = len(codes)
    done = 0

    for batch_idx, batch in enumerate(chunks(codes, max(10, min(80, batch_size)))):
        url = TENCENT_QT_API + ",".join("hk" + code_to_5(c) for c in batch)
        text = None
        last_err = ""
        for attempt in range(4):
            try:
                r = cffi_requests.get(
                    url, impersonate="chrome", timeout=25,
                    headers={"Referer": "https://gu.qq.com/", "User-Agent": UA},
                )
                r.raise_for_status()
                text = r.content.decode("gbk", errors="replace")
                break
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                time.sleep(1.2 * (attempt + 1))
        if text is None:
            errors.extend((code_to_hk(c), f"騰訊行情失敗：{last_err}") for c in batch)
        else:
            for line in text.split(";"):
                m = re.search(r'v_hk(\d{5})="(.*)"', line.strip())
                if not m:
                    continue
                p = m.group(2).split("~")
                if len(p) < 76:
                    continue
                hk_code = f"HK.{m.group(1)}"
                price = _num(p[3])
                cap_yi = _num(p[45])
                item = {
                    "code": hk_code,
                    "name": safe_str(p[1]),
                    "eng_name": safe_str(p[46]) if len(p) > 46 else "",
                    "last_price": price,
                    "prev_close": _num(p[4]),
                    "open": _num(p[5]),
                    "volume": _num(p[6]) or 0.0,
                    "quote_time": safe_str(p[30]),
                    "change": _num(p[31]),
                    "change_pct": _num(p[32]),
                    "high": _num(p[33]),
                    "low": _num(p[34]),
                    "turnover": _num(p[37]) or 0.0,  # 當日成交額 HKD
                    "float_market_cap": (_num(p[44]) or 0.0) * 1e8 if _num(p[44]) is not None else None,
                    "market_cap": cap_yi * 1e8 if cap_yi is not None else None,
                    "pe": _num(p[39]),
                    "lot_size": int(_num(p[60]) or 0),
                    "total_shares": _num(p[69]),
                    "h_shares": _num(p[70]),
                    "currency": safe_str(p[75]) if len(p) > 75 else "HKD",
                    "source": "tencent_quote",
                }
                item["suspension"] = bool(
                    price is None or price <= 0 or item["market_cap"] is None or item["market_cap"] <= 0
                )
                out[hk_code] = item
            missing = [c for c in batch if code_to_hk(c) not in out]
            errors.extend((code_to_hk(c), "騰訊行情無返回") for c in missing)
        done += len(batch)
        if on_progress:
            on_progress(done, total)
        if batch_idx + 1 < (total + batch_size - 1) // batch_size and pause > 0:
            time.sleep(pause)
    return out, errors


def get_universe_and_snapshots(
    settings: Settings,
    on_progress: Callable[[int, int], None] | None = None,
) -> tuple[list[UniverseStock], dict[str, dict[str, Any]], list[tuple[str, str]], str]:
    """HKEX 主板正股名單 + 騰訊行情快照。回傳 (universe, snapshots, errors, source_label)。"""
    mb = load_hk_main_board()
    hk_codes = [f"HK.{c}" for c in mb["code"].astype(str)]
    snaps, errors = fetch_tencent_quotes(hk_codes, settings, on_progress=on_progress)

    name_en = dict(zip(hk_codes, mb["name_en"].astype(str)))
    lot_by_code = dict(zip(hk_codes, mb["board_lot"].astype(int)))
    universe: list[UniverseStock] = []
    for hk in hk_codes:
        snap = snaps.get(hk) or {}
        name = safe_str(snap.get("name")) or name_en.get(hk, "") or hk
        if snap:
            snap["name"] = name
        universe.append(
            UniverseStock(
                code=hk,
                name=name,
                lot_size=int(snap.get("lot_size") or lot_by_code.get(hk, 0) or 0),
                exchange_type="HK_MAINBOARD",
                security_type="STOCK",
            )
        )
    label = f"HKEX List of Securities（Equity Securities (Main Board), HKD；{len(universe)} 隻）"
    return universe, snaps, errors, label


def market_cap_from_snapshot(row: dict[str, Any]) -> float | None:
    for key in ("market_cap", "total_market_val", "market_val", "total_market_value"):
        val = safe_float(row.get(key))
        if val and val > 0:
            return val
    price = safe_float(row.get("last_price"))
    if price and price > 0:
        for key in ("total_shares", "issued_shares", "shares_outstanding"):
            shares = safe_float(row.get(key))
            if shares and shares > 0:
                return price * shares
    return None


def circ_market_cap_from_snapshot(row: dict[str, Any]) -> float | None:
    for key in ("float_market_cap", "circular_market_val", "circ_market_val"):
        val = safe_float(row.get(key))
        if val and val > 0:
            return val
    price = safe_float(row.get("last_price"))
    if price and price > 0:
        shares = safe_float(row.get("h_shares"))
        if shares and shares > 0:
            return price * shares
    return None


# ==========================================================================
# 3) 日線 OHLCV（前復權 qfq）
# ==========================================================================
@dataclass
class FetchState:
    """跨股票共用的抓取狀態（東方財富斷路器；支援 prewarm 多線程）。"""

    source_order: list[str] = field(default_factory=lambda: ["tencent_sina"])
    em_breaker: int = 2
    em_open: bool = True
    em_consecutive_fail: int = 0
    lock: Any = field(default_factory=threading.Lock, repr=False)

    @classmethod
    def from_settings(cls, settings: Settings) -> "FetchState":
        order = [
            s.strip().lower()
            for s in str(getattr(settings, "data_source_order", "tencent_sina")).split(",")
            if s.strip()
        ]
        order = [s for s in order if s in ("eastmoney", "tencent_sina")] or ["tencent_sina"]
        st = cls(source_order=order, em_breaker=max(1, int(getattr(settings, "em_breaker", 2))))
        st.em_open = "eastmoney" in order
        return st


def _sanitize_ohlc(df: pd.DataFrame) -> pd.DataFrame:
    """OHLC envelope 修正（高 ≥ max(開,收)、低 ≤ min(開,收)），並重算受影響行 amplitude。"""
    if df.empty:
        return df
    d = df.reset_index(drop=True).copy()
    hi = d[["open", "close"]].max(axis=1)
    lo = d[["open", "close"]].min(axis=1)
    mask = (d["high"] < hi - 1e-9) | (d["low"] > lo + 1e-9) | (d["high"] < d["low"])
    if not mask.any():
        return d
    prev_close = d["close"].shift(1)
    for idx in d.index[mask]:
        r = d.loc[idx]
        nh = max(r["open"], r["high"], r["low"], r["close"])
        nl = min(r["open"], r["high"], r["low"], r["close"])
        d.at[idx, "high"] = round(nh, 4)
        d.at[idx, "low"] = round(nl, 4)
        pc = prev_close.iloc[idx]
        if "amplitude" in d.columns and pd.notna(pc) and pc:
            d.at[idx, "amplitude"] = round((nh - nl) / pc * 100, 2)
    return d


def _eastmoney_fetch(code5: str, start: date, end: date) -> pd.DataFrame:
    params = {
        "secid": f"116.{code5}",
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "klt": "101",
        "fqt": "1",
        "beg": start.strftime("%Y%m%d"),
        "end": end.strftime("%Y%m%d"),
    }
    r = cffi_requests.get(EM_API, params=params, impersonate="chrome", timeout=20, headers=EM_HEADERS)
    r.raise_for_status()
    payload = r.json()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not data or not data.get("klines"):
        return pd.DataFrame()
    rows = [line.split(",") for line in data["klines"] if len(line.split(",")) >= 11]
    df = pd.DataFrame(
        [x[:11] for x in rows],
        columns=["date", "open", "close", "high", "low", "volume", "amount",
                 "amplitude", "pct_change", "change", "turnover_rate"],
    )
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    for c in ["open", "close", "high", "low", "volume", "amount", "amplitude", "pct_change", "change", "turnover_rate"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["date", "open", "close", "high", "low"]).sort_values("date").reset_index(drop=True)
    if df.empty:
        return df
    df["date"] = df["date"].dt.strftime("%Y-%m-%d")
    df["name"] = safe_str(data.get("name")) or code5
    df["source"] = "eastmoney_qfq"
    df["turnover"] = df["turnover_rate"]  # 換手率 %（標準格式用）
    return df[[
        "date", "name", "open", "high", "low", "close", "volume", "amount",
        "amplitude", "pct_change", "change", "turnover", "source",
    ]]


def _tencent_raw_fetch(code5: str, dl_start: date, dl_end: date) -> pd.DataFrame:
    url = (
        f"{TENCENT_KLINE_API}?param=hk{code5},day,{dl_start:%Y-%m-%d},{dl_end:%Y-%m-%d},800"
    )
    last_err = ""
    for attempt in range(4):
        try:
            r = cffi_requests.get(
                url, impersonate="chrome", timeout=20,
                headers={"Referer": "https://gu.qq.com/", "User-Agent": UA},
            )
            r.raise_for_status()
            d = r.json()["data"][f"hk{code5}"]
            rows = d.get("day") or d.get("qfqday") or d.get("hfqday")
            if not rows:
                raise ValueError("no day rows")
            # 騰訊欄位順序：日期、開、收、高、低、成交量（注意不是 OHLC）
            df = pd.DataFrame(
                [x[:6] for x in rows],
                columns=["date", "open", "close", "high", "low", "volume"],
            )
            df["date"] = pd.to_datetime(df["date"], errors="coerce")
            for c in ["open", "close", "high", "low", "volume"]:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            df = (
                df.dropna(subset=["date", "open", "close", "high", "low", "volume"])
                .sort_values("date").drop_duplicates("date", keep="last").reset_index(drop=True)
            )
            if df.empty:
                raise ValueError("empty day rows")
            return df
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"騰訊日線失敗：{last_err}")


def _sina_factor_fetch(code5: str) -> pd.DataFrame:
    """直接抓新浪 qfq.js（`var hk00021qfq={"total":..,"data":[{"d":"YYYY-MM-DD","f":"factor"},...]}`）。

    不經 AKShare stock_hk_daily(adjust="qfq-factor")：該函數每次都會先下載全量日線並用
    py_mini_racer(V8) 解碼，慢（2-4 秒/隻）且在 ThreadPoolExecutor 下會令 V8 crash。
    直接抓 qfq.js 只需 0.05-0.3 秒、純 JSON、可安全並行。
    """
    last_err = ""
    for attempt in range(4):
        try:
            r = cffi_requests.get(
                SINA_QFQ_FACTOR_URL.format(code5),
                impersonate="chrome",
                timeout=15,
                headers={"Referer": "https://stock.finance.sina.com.cn/", "User-Agent": UA},
            )
            r.raise_for_status()
            txt = r.text.strip()
            if "{" not in txt or "}" not in txt:
                raise ValueError("qfq.js 內容格式異常")
            obj = json.loads(txt[txt.index("{") : txt.rindex("}") + 1])
            data = obj.get("data") or []
            if not data:
                raise ValueError("qfq factor data 為空")
            f = pd.DataFrame(data).rename(columns={"d": "date", "f": "qfq_factor"})
            f["date"] = pd.to_datetime(f["date"], errors="coerce")
            f["qfq_factor"] = pd.to_numeric(f["qfq_factor"], errors="coerce")
            f = (
                f.dropna(subset=["date", "qfq_factor"])
                .sort_values("date")
                .drop_duplicates("date", keep="last")
                .reset_index(drop=True)
            )
            if f.empty:
                raise ValueError("qfq factor 清洗後為空")
            return f[["date", "qfq_factor"]]
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(1.2 * (attempt + 1))
    # 最後備援：AKShare（單線程鎖，避免 V8 crash）
    try:
        with _AK_LOCK:
            ak = _akshare()
            f = ak.stock_hk_daily(symbol=code5, adjust="qfq-factor")
        f = f.copy()
        f["date"] = pd.to_datetime(f["date"])
        f["qfq_factor"] = pd.to_numeric(f["qfq_factor"], errors="coerce")
        return f.dropna(subset=["date", "qfq_factor"]).sort_values("date")[["date", "qfq_factor"]].reset_index(drop=True)
    except Exception as exc:
        raise RuntimeError(f"新浪 qfq 因子失敗：{last_err}；AKShare fallback：{exc}")


def _sina_raw_amount_fetch(code5: str) -> pd.DataFrame:
    ak = _akshare()
    last_err = ""
    for attempt in range(3):
        try:
            d = ak.stock_hk_daily(symbol=code5, adjust="")
            if d is None or d.empty:
                raise ValueError("empty sina raw")
            d = d.copy()
            d["date"] = pd.to_datetime(d["date"])
            d["amount"] = pd.to_numeric(d["amount"], errors="coerce")
            return d[["date", "amount"]].drop_duplicates("date", keep="last")
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"新浪成交額失敗：{last_err}")


def _tencent_sina_fetch(
    code5: str, name: str, start: date, end: date, fetch_amount: bool = False
) -> pd.DataFrame:
    dl_start = start - timedelta(days=30)  # 多抓一個月，用於計區間第一日之前收盤
    t = _tencent_raw_fetch(code5, dl_start, end)

    fac = _sina_factor_fetch(code5)
    m = pd.merge_asof(
        t.sort_values("date"), fac.sort_values("date"), on="date", direction="backward"
    )
    if m["qfq_factor"].isna().any():
        raise ValueError(f"qfq 因子缺失 {int(m['qfq_factor'].isna().sum())} 行")

    m["raw_low"] = m["low"].astype(float)
    m["raw_high"] = m["high"].astype(float)
    for c in ["open", "high", "low", "close"]:
        m[c] = (m[c].astype(float) * m["qfq_factor"].astype(float)).round(4)
    m["volume"] = m["volume"].round().astype("int64")

    if fetch_amount:
        amt = _sina_raw_amount_fetch(code5)
        m = m.merge(amt, on="date", how="left")
        # 只作粗略檢查（對照未復權高低），不阻止入 cache
    else:
        m["amount"] = float("nan")

    m["prev_close"] = m["close"].shift(1)
    s_ts, e_ts = pd.Timestamp(start), pd.Timestamp(end)
    d = m[(m["date"] >= s_ts) & (m["date"] <= e_ts)].copy()
    if d.empty:
        raise ValueError("指定日期範圍無日線")
    d["amplitude"] = ((d["high"] - d["low"]) / d["prev_close"] * 100).round(2)
    d["pct_change"] = ((d["close"] / d["prev_close"] - 1) * 100).round(2)
    d["change"] = (d["close"] - d["prev_close"]).round(4)
    d["turnover"] = pd.NA  # 換手率（免費備援沒有）
    d["name"] = name or code5
    d["source"] = "tencent_sina_qfq"
    d["date"] = d["date"].dt.strftime("%Y-%m-%d")
    d = d.dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
    return d[[
        "date", "name", "open", "high", "low", "close", "volume", "amount",
        "amplitude", "pct_change", "change", "turnover", "source",
    ]]


def _standard_to_cache(std: pd.DataFrame, hk_code: str) -> pd.DataFrame:
    """skill 14 欄標準格式 → 本 project 的 cache 格式（兼容舊 Futu 欄名）。"""
    if std is None or std.empty:
        return pd.DataFrame(columns=CACHE_COLS)
    d = std.copy().sort_values("date").reset_index(drop=True)
    d = _sanitize_ohlc(d)
    out = pd.DataFrame(
        {
            "code": hk_code,
            "name": d["name"].fillna("").astype(str),
            "time_key": d["date"].astype(str) + " 00:00:00",
            "open": pd.to_numeric(d["open"], errors="coerce"),
            "close": pd.to_numeric(d["close"], errors="coerce"),
            "high": pd.to_numeric(d["high"], errors="coerce"),
            "low": pd.to_numeric(d["low"], errors="coerce"),
            "volume": pd.to_numeric(d["volume"], errors="coerce").fillna(0).astype("int64"),
            # 舊 Futu cache 的 turnover 是成交額（HKD）；這裡保持一致
            "turnover": pd.to_numeric(d["amount"], errors="coerce"),
            "change_rate": pd.to_numeric(d["pct_change"], errors="coerce"),
            "date": d["date"].astype(str),
            "amount": pd.to_numeric(d["amount"], errors="coerce"),
            "amplitude": pd.to_numeric(d["amplitude"], errors="coerce"),
            "change": pd.to_numeric(d["change"], errors="coerce"),
            "source": d["source"].astype(str),
        }
    )
    return out[CACHE_COLS]


def fetch_history_kline(
    code: str,
    settings: Settings,
    state: FetchState | None = None,
    name: str | None = None,
    start: str | date | None = None,
    end: str | date | None = None,
) -> pd.DataFrame:
    """抓取日線（前復權 qfq），回傳本 project 的 cache 格式 DataFrame。

    來源順序由 settings.data_source_order 決定（預設 tencent_sina）：
      - eastmoney：東方財富 push2his kline（1 個請求；有換手率；被限流時由斷路器停用）
      - tencent_sina：騰訊原始日線 × 新浪 qfq 因子（2 個請求；穩定）
    """
    hk_code = code_to_hk(code)
    code5 = code_to_5(code)
    st = state or FetchState.from_settings(settings)

    if end is None:
        end_d = latest_completed_trade_date(settings) or date.today()
        end_d = pd.Timestamp(end_d).date()
    else:
        end_d = pd.Timestamp(end).date()
    if start is None:
        start_d = (pd.Timestamp(end_d) - pd.DateOffset(years=max(1, int(settings.history_years))) + pd.Timedelta(days=1)).date()
    else:
        start_d = pd.Timestamp(start).date()
    if start_d > end_d:
        start_d = (pd.Timestamp(end_d) - pd.DateOffset(years=max(1, int(settings.history_years)))).date()

    errors: list[str] = []

    if "eastmoney" in st.source_order:
        with st.lock:
            em_open = st.em_open
        if em_open:
            em_err = ""
            for attempt in range(2):
                try:
                    std = _eastmoney_fetch(code5, start_d, end_d)
                    with st.lock:
                        st.em_consecutive_fail = 0
                    if std is not None and not std.empty:
                        if name:
                            std["name"] = name
                        return _standard_to_cache(std, hk_code)
                    em_err = "東方財富無日線資料"
                    break  # nodata 不計入斷路器，試備援
                except Exception as exc:
                    em_err = f"{type(exc).__name__}: {exc}"
                    if attempt == 0:
                        time.sleep(1.0)
            if em_err and "無日線資料" not in em_err:
                errors.append(f"東方財富：{em_err}")
                with st.lock:
                    st.em_consecutive_fail += 1
                    if st.em_consecutive_fail >= st.em_breaker and st.em_open:
                        st.em_open = False

    if "tencent_sina" in st.source_order:
        try:
            std = _tencent_sina_fetch(code5, name or hk_code, start_d, end_d, fetch_amount=bool(settings.fetch_amount))
            if std is not None and not std.empty:
                if name:
                    std["name"] = name
                return _standard_to_cache(std, hk_code)
            errors.append("騰訊+新浪：無日線資料")
        except Exception as exc:
            errors.append(f"騰訊+新浪：{type(exc).__name__}: {exc}")

    raise RuntimeError("；".join(errors) or "所有免費日線來源均失敗")


# ==========================================================================
# 4) 最後已完成交易日
# ==========================================================================
def _fallback_trade_date() -> str:
    now_hkt = datetime.now(HKT)
    minutes = now_hkt.hour * 60 + now_hkt.minute
    d = now_hkt.date()
    if now_hkt.weekday() < 5 and minutes >= 16 * 60 + 10:
        return d.strftime("%Y-%m-%d")
    d = d - timedelta(days=1)
    if now_hkt.weekday() < 5:
        # 今天未收市 → 上一個工作日
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        return d.strftime("%Y-%m-%d")
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def latest_completed_trade_date(settings: Settings | None = None, ttl_sec: float = 600.0) -> str:
    """最近一個已收市港股交易日（HKT 16:10 後計當日）。用騰訊 00700 日線取實際交易日，失敗用工作日推算。"""
    today = datetime.now(HKT).date()
    cache_key = today.strftime("%Y-%m-%d")
    now = time.time()
    with _LAST_DATE_LOCK:
        if _LAST_DATE_CACHE["key"] == cache_key and (now - _LAST_DATE_CACHE["ts"]) < ttl_sec:
            return str(_LAST_DATE_CACHE["value"])
    result: str | None = None
    try:
        t = _tencent_raw_fetch("00700", today - timedelta(days=25), today)
        days = sorted(t["date"].dt.strftime("%Y-%m-%d").unique().tolist())
        if days:
            now_hkt = datetime.now(HKT)
            minutes = now_hkt.hour * 60 + now_hkt.minute
            if days[-1] == cache_key and minutes < 16 * 60 + 10 and len(days) >= 2:
                result = days[-2]
            else:
                result = days[-1]
    except Exception:
        result = None
    if not result:
        result = _fallback_trade_date()
    with _LAST_DATE_LOCK:
        _LAST_DATE_CACHE.update({"key": cache_key, "ts": now, "value": result})
    return result


# ==========================================================================
# 5) 快取讀寫（兼容舊 Futu cache）
# ==========================================================================
def cache_path_for(code: str, cache_dir: Any = CACHE_DIR) -> Path:
    safe_code = code_to_hk(code).replace(".", "_").replace(":", "_")
    return Path(cache_dir) / f"{safe_code}_3y.csv"


def normalize_cache_df(df: pd.DataFrame, code: str | None = None) -> pd.DataFrame:
    """把舊 Futu cache 或新免費 cache 統一成 cache 格式（排序、補欄、轉數值）。"""
    if df is None or df.empty:
        return pd.DataFrame(columns=CACHE_COLS)
    d = df.copy()
    if "date" not in d.columns:
        if "time_key" in d.columns:
            d["date"] = d["time_key"].astype(str).str.slice(0, 10)
        else:
            raise ValueError("cache 缺少 date / time_key 欄位")
    else:
        d["date"] = d["date"].astype(str).str.slice(0, 10)
    for c in ["open", "close", "high", "low", "volume", "turnover", "change_rate", "amount", "amplitude", "change"]:
        if c in d.columns:
            d[c] = pd.to_numeric(d[c], errors="coerce")
    hk = code_to_hk(code) if code else None
    if "code" in d.columns:
        # 向量化：每檔股票只有一個 code，唔好逐行 regex
        s = d["code"].astype(str).str.strip()
        uniq = [u for u in s.unique().tolist() if u and u.lower() not in ("nan", "none", "<na>")]
        mapping = {u: code_to_hk(u) for u in uniq}
        d["code"] = s.map(mapping).fillna(hk or "")
    elif hk:
        d["code"] = hk
    if "amount" not in d.columns:
        # 舊 Futu cache 的 turnover 其實是成交額（HKD）
        d["amount"] = d["turnover"] if "turnover" in d.columns else pd.NA
    if "turnover" not in d.columns:
        d["turnover"] = d["amount"]
    if "change_rate" not in d.columns:
        d["change_rate"] = pd.NA
    if "source" not in d.columns:
        d["source"] = "futu_legacy"
    else:
        d["source"] = d["source"].fillna("futu_legacy").replace("", "futu_legacy")
    if "time_key" not in d.columns:
        d["time_key"] = d["date"].astype(str) + " 00:00:00"
    if "name" not in d.columns:
        d["name"] = ""
    d["name"] = d["name"].fillna("").astype(str)
    if hk:
        d.loc[d["code"].astype(str) == "", "code"] = hk
    d = (
        d.dropna(subset=["date"])
        .sort_values("date")
        .drop_duplicates("date", keep="last")
        .reset_index(drop=True)
    )
    for c in CACHE_COLS:
        if c not in d.columns:
            d[c] = pd.NA
    extra = [c for c in d.columns if c not in CACHE_COLS]
    return d[CACHE_COLS + extra]


def load_cached_kline(
    code: str, cache_dir: Any = CACHE_DIR, expected_last_date: str | None = None
) -> pd.DataFrame | None:
    """讀取本機 3 年日線快取（兼容舊 Futu 格式）；如指定 expected_last_date，太舊回傳 None。"""
    path = cache_path_for(code, cache_dir)
    if not path.exists():
        return None
    try:
        df = pd.read_csv(path, encoding="utf-8-sig", dtype={"code": str, "name": str, "source": str})
    except Exception:
        return None
    if df is None or df.empty:
        return None
    # 新免費格式快路徑：已有全部 15 欄且日期已排序，免逐欄重算；舊 Futu 格式才行 normalize
    if all(c in df.columns for c in CACHE_COLS):
        df["date"] = df["date"].astype(str).str.slice(0, 10)
        if not df["date"].is_monotonic_increasing:
            df = normalize_cache_df(df, code=code)
    else:
        try:
            df = normalize_cache_df(df, code=code)
        except Exception:
            return None
    if df.empty:
        return None
    last_date = str(df["date"].max())
    if not last_date or last_date == "nan":
        return None
    if expected_last_date and last_date < expected_last_date:
        return None
    return df


def save_kline_cache(code: str, df: pd.DataFrame, cache_dir: Any = CACHE_DIR) -> str:
    path = cache_path_for(code, cache_dir)
    Path(cache_dir).mkdir(parents=True, exist_ok=True)
    out = normalize_cache_df(df, code=code)
    out.to_csv(path, index=False, encoding="utf-8-sig")
    return str(path)


# ==========================================================================
# 6) 快取統計 / 健康資訊
# ==========================================================================
def build_cache_stats(cache_dir: Any = CACHE_DIR) -> dict[str, Any]:
    files = sorted(Path(cache_dir).glob("*_3y.csv"))
    by_source: dict[str, int] = {}
    total_rows = 0
    latest_date = ""
    earliest_date = ""
    for p in files:
        try:
            df = pd.read_csv(p, encoding="utf-8-sig", usecols=lambda c: c in ("date", "time_key", "source"))
        except Exception:
            continue
        if df.empty:
            continue
        if "date" not in df.columns:
            if "time_key" not in df.columns:
                continue
            dates = df["time_key"].astype(str).str.slice(0, 10)
        else:
            dates = df["date"].astype(str).str.slice(0, 10)
        total_rows += len(df)
        mx = str(dates.max())
        mn = str(dates.min())
        latest_date = max(latest_date, mx) if latest_date else mx
        earliest_date = min(earliest_date, mn) if earliest_date else mn
        if "source" in df.columns:
            src = safe_str(df["source"].dropna().iloc[-1]) if not df["source"].dropna().empty else ""
            src = src or "futu_legacy"
        else:
            src = "futu_legacy"
        by_source[src] = by_source.get(src, 0) + 1
    return {
        "files": len(files),
        "rows": total_rows,
        "latest_date": latest_date,
        "earliest_date": earliest_date,
        "by_source": by_source,
        "updated_at": datetime.now(HKT).replace(microsecond=0).isoformat(),
    }


def write_cache_stats(cache_dir: Any = CACHE_DIR) -> dict[str, Any]:
    stats = build_cache_stats(cache_dir)
    CACHE_STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_STATS_PATH.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    return stats


def read_cache_stats(cache_dir: Any = CACHE_DIR) -> dict[str, Any]:
    try:
        if CACHE_STATS_PATH.exists():
            data = json.loads(CACHE_STATS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    files = list(Path(cache_dir).glob("*_3y.csv"))
    return {"files": len(files), "rows": None, "latest_date": "", "earliest_date": "", "by_source": {}, "updated_at": ""}


def health_info(settings: Settings | None = None) -> dict[str, Any]:
    cache = read_cache_stats()
    hkex_cached = False
    hkex_updated = ""
    if HKEX_PARSED_PATH.exists():
        hkex_cached = True
        hkex_updated = datetime.fromtimestamp(HKEX_PARSED_PATH.stat().st_mtime, HKT).strftime("%Y-%m-%d %H:%M")
    return {
        "data_mode": "free",
        "source_order": settings.data_source_order if settings else Settings().data_source_order,
        "hkex_list": {"cached": hkex_cached, "updated_at": hkex_updated},
        "cache": cache,
    }
