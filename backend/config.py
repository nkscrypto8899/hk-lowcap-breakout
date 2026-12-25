from __future__ import annotations

import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
# 可用環境變數 HKLC_DATA_DIR 指向其他資料夾（測試／多資料集）
DATA_DIR = Path(os.getenv("HKLC_DATA_DIR") or (BASE_DIR / "data")).resolve()
CACHE_DIR = DATA_DIR / "cache"
DB_PATH = DATA_DIR / "app.db"
# 掃描規則設定檔（Excel）；可用 HKLC_RULES_PATH 覆寫
RULES_PATH = Path(os.getenv("HKLC_RULES_PATH") or (DATA_DIR / "rules.xlsx")).resolve()
# GitHub Actions／每日 job 用嘅持久化狀態（會 commit 入 repo）
STATE_PATH = DATA_DIR / "state.json"
HISTORY_PATH = DATA_DIR / "signals_history.json"
RUNS_HISTORY_PATH = DATA_DIR / "runs_history.json"
# 靜態 Dashboard 輸出目錄（GitHub Pages／Cloudflare Pages 用）
DOCS_DIR = Path(os.getenv("HKLC_DOCS_DIR") or (BASE_DIR / "docs")).resolve()

for p in (DATA_DIR, CACHE_DIR):
    p.mkdir(parents=True, exist_ok=True)


def env(name: str, default: str) -> str:
    val = os.getenv(name)
    return val if val is not None and val != "" else default


def _as_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    return str(v).strip().lower() in ("1", "true", "yes", "on")


VALID_SOURCES = ("eastmoney", "tencent_sina")


@dataclass
class Settings:
    # ---- 免費數據源（不需要 Futu OpenD / Futu 額度）----
    # 可選："tencent_sina"（預設，最穩定）、"eastmoney,tencent_sina"（東財優先，限流即切換）、"eastmoney"
    data_source_order: str = env("DATA_SOURCE_ORDER", "tencent_sina")
    em_breaker: int = int(env("EM_BREAKER", "2"))  # 東方財富連續失敗幾隻即停用主來源
    fetch_amount: bool = _as_bool(env("FETCH_AMOUNT", "0"))  # 備援額外抓新浪成交額（較慢；OHLCV 不需要）

    # Scan scope / filters
    market: str = "HK"
    mainboard_only: bool = True  # 只掃香港主板正股（HKEX 官方名單 Equity Securities (Main Board), HKD）
    min_market_cap_hkd: float = 0.0
    max_market_cap_hkd: float = 300_000_000  # 預設 0-3 億，可自行修改
    min_avg_turnover_hkd: float = 0.0  # optional noise filter（用騰訊快照當日成交額）
    min_price_hkd: float = 0.0

    # History / signal params
    history_years: int = 3
    consolidation_days: int = 20
    range_pct_max: float = 0.15  # 15%
    breakout_buffer_pct: float = 0.01  # 1%
    volume_lookback_days: int = 20
    volume_multiplier: float = 2.0
    cooldown_days: int = 5

    # Scheduling
    auto_scan_enabled: bool = True
    scan_hour: int = 16
    scan_minute: int = 30
    timezone: str = "Asia/Hong_Kong"

    # Performance / politeness
    quote_batch_size: int = 60  # 騰訊行情一次最多約 60 隻
    quote_batch_pause_sec: float = 0.15
    kline_batch_pause_sec: float = 0.25  # 每隻成功下載後休息（免費來源，無硬性額度）
    max_candidates_per_scan: int = 0  # 0 = 不限（0-3億市值目前約 720 隻）

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Settings":
        base = cls()
        if not data:
            return base
        for k, v in data.items():
            if hasattr(base, k):
                setattr(base, k, v)

        # ---- basic normalization ----
        order = [s.strip().lower() for s in str(base.data_source_order).replace(" ", ",").split(",") if s.strip()]
        order = [s for s in order if s in VALID_SOURCES]
        base.data_source_order = ",".join(dict.fromkeys(order)) or "tencent_sina"
        base.em_breaker = max(1, int(base.em_breaker))
        base.fetch_amount = _as_bool(base.fetch_amount)

        base.history_years = max(1, int(base.history_years))
        base.consolidation_days = max(5, int(base.consolidation_days))
        base.volume_lookback_days = max(5, int(base.volume_lookback_days))
        base.cooldown_days = max(0, int(base.cooldown_days))
        base.max_candidates_per_scan = max(0, int(base.max_candidates_per_scan))
        base.mainboard_only = True  # 固定只掃主板正股
        base.min_market_cap_hkd = max(0.0, float(base.min_market_cap_hkd))
        base.max_market_cap_hkd = max(0.0, float(base.max_market_cap_hkd))
        if base.min_market_cap_hkd > base.max_market_cap_hkd:
            base.min_market_cap_hkd, base.max_market_cap_hkd = (
                base.max_market_cap_hkd,
                base.min_market_cap_hkd,
            )
        base.range_pct_max = float(base.range_pct_max)
        base.breakout_buffer_pct = float(base.breakout_buffer_pct)
        base.volume_multiplier = float(base.volume_multiplier)
        base.min_avg_turnover_hkd = float(base.min_avg_turnover_hkd)
        base.min_price_hkd = float(base.min_price_hkd)
        base.quote_batch_size = max(10, min(80, int(base.quote_batch_size)))
        base.quote_batch_pause_sec = max(0.0, float(base.quote_batch_pause_sec))
        base.kline_batch_pause_sec = max(0.0, float(base.kline_batch_pause_sec))
        base.scan_hour = max(0, min(23, int(base.scan_hour)))
        base.scan_minute = max(0, min(59, int(base.scan_minute)))
        return base
