from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from config import DB_PATH, Settings


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS settings (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  json TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scan_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL,
  trigger_type TEXT NOT NULL,
  params_json TEXT,
  universe_count INTEGER DEFAULT 0,
  market_cap_matched_count INTEGER DEFAULT 0,
  scanned_count INTEGER DEFAULT 0,
  signal_count INTEGER DEFAULT 0,
  error_count INTEGER DEFAULT 0,
  message TEXT
);

CREATE TABLE IF NOT EXISTS scan_run_errors (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL,
  code TEXT,
  stage TEXT,
  message TEXT NOT NULL,
  created_at TEXT NOT NULL,
  FOREIGN KEY(run_id) REFERENCES scan_runs(id)
);

CREATE TABLE IF NOT EXISTS scan_candidates (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER NOT NULL,
  code TEXT NOT NULL,
  name TEXT,
  market_cap_hkd REAL,
  status TEXT NOT NULL DEFAULT 'pending',
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(run_id, code),
  FOREIGN KEY(run_id) REFERENCES scan_runs(id)
);

CREATE INDEX IF NOT EXISTS idx_candidates_run ON scan_candidates(run_id);

CREATE TABLE IF NOT EXISTS signals (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER,
  strategy_id TEXT NOT NULL DEFAULT 'breakout',
  code TEXT NOT NULL,
  name TEXT,
  signal_date TEXT NOT NULL,
  market_cap_hkd REAL,
  close_price REAL,
  breakout_level REAL,
  breakout_pct REAL,
  volume REAL,
  avg_volume REAL,
  volume_ratio REAL,
  range_pct REAL,
  consolidation_days INTEGER,
  reason_json TEXT,
  metrics_json TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(code, signal_date, strategy_id)
);

CREATE INDEX IF NOT EXISTS idx_signals_date ON signals(signal_date DESC);
CREATE INDEX IF NOT EXISTS idx_signals_code ON signals(code);

CREATE TABLE IF NOT EXISTS stock_cache (
  code TEXT PRIMARY KEY,
  name TEXT,
  market_cap_hkd REAL,
  last_price REAL,
  last_kline_date TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategies (
  id TEXT PRIMARY KEY,
  name TEXT,
  enabled INTEGER NOT NULL DEFAULT 1,
  group_logic TEXT NOT NULL DEFAULT 'OR',
  cooldown_days INTEGER NOT NULL DEFAULT 5,
  note TEXT,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS strategy_rules (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  strategy_id TEXT NOT NULL,
  group_key TEXT NOT NULL DEFAULT 'A',
  seq INTEGER NOT NULL DEFAULT 0,
  rule_type TEXT NOT NULL,
  params_json TEXT NOT NULL DEFAULT '{}',
  enabled INTEGER NOT NULL DEFAULT 1,
  note TEXT,
  row_no INTEGER,
  FOREIGN KEY(strategy_id) REFERENCES strategies(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_strategy_rules_strategy ON strategy_rules(strategy_id, seq);

CREATE TABLE IF NOT EXISTS rules_meta (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  source_path TEXT,
  file_mtime REAL,
  imported_at TEXT,
  last_error TEXT
);

CREATE TABLE IF NOT EXISTS notification_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  created_at TEXT NOT NULL,
  trade_date TEXT,
  run_id INTEGER,
  channel TEXT NOT NULL DEFAULT 'telegram',
  status TEXT NOT NULL,
  error TEXT,
  message_preview TEXT
);
"""

# 新 signals 表定義（用於舊 DB 遷移）
SIGNALS_NEW_SQL = """
CREATE TABLE signals_new (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id INTEGER,
  strategy_id TEXT NOT NULL DEFAULT 'breakout',
  code TEXT NOT NULL,
  name TEXT,
  signal_date TEXT NOT NULL,
  market_cap_hkd REAL,
  close_price REAL,
  breakout_level REAL,
  breakout_pct REAL,
  volume REAL,
  avg_volume REAL,
  volume_ratio REAL,
  range_pct REAL,
  consolidation_days INTEGER,
  reason_json TEXT,
  metrics_json TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(code, signal_date, strategy_id)
)
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def db_conn(db_path: Path = DB_PATH) -> Iterator[sqlite3.Connection]:
    conn = _connect(db_path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _ensure_signals_schema(conn: sqlite3.Connection) -> None:
    """舊 DB 的 signals 表只有 UNIQUE(code, signal_date)；重建為多策略版本並保留舊紀錄。"""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(signals)").fetchall()}
    if not cols:
        return
    if not ("strategy_id" in cols and "metrics_json" in cols):
        conn.executescript(
            f"""
            PRAGMA foreign_keys=OFF;
            DROP TABLE IF EXISTS signals_new;
            {SIGNALS_NEW_SQL};
            INSERT INTO signals_new (
              id, run_id, strategy_id, code, name, signal_date, market_cap_hkd, close_price,
              breakout_level, breakout_pct, volume, avg_volume, volume_ratio, range_pct,
              consolidation_days, reason_json, metrics_json, created_at
            )
            SELECT id, run_id, 'breakout', code, name, signal_date, market_cap_hkd, close_price,
              breakout_level, breakout_pct, volume, avg_volume, volume_ratio, range_pct,
              consolidation_days, reason_json, NULL, created_at
            FROM signals;
            DROP TABLE signals;
            ALTER TABLE signals_new RENAME TO signals;
            CREATE INDEX IF NOT EXISTS idx_signals_date ON signals(signal_date DESC);
            CREATE INDEX IF NOT EXISTS idx_signals_code ON signals(code);
            """
        )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_signals_strategy ON signals(strategy_id)")


def init_db(db_path: Path = DB_PATH) -> None:
    with db_conn(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        _ensure_signals_schema(conn)
        row = conn.execute("SELECT id FROM settings WHERE id=1").fetchone()
        if not row:
            conn.execute(
                "INSERT INTO settings (id, json, updated_at) VALUES (1, ?, ?)",
                (json.dumps(Settings().to_dict(), ensure_ascii=False), utc_now_iso()),
            )


def get_settings(db_path: Path = DB_PATH) -> Settings:
    init_db(db_path)
    with db_conn(db_path) as conn:
        row = conn.execute("SELECT json FROM settings WHERE id=1").fetchone()
    if not row:
        return Settings()
    try:
        data = json.loads(row["json"])
    except Exception:
        data = {}
    return Settings.from_dict(data)


def save_settings(settings: Settings, db_path: Path = DB_PATH) -> Settings:
    init_db(db_path)
    normalized = Settings.from_dict(settings.to_dict())
    with db_conn(db_path) as conn:
        conn.execute(
            "UPDATE settings SET json=?, updated_at=? WHERE id=1",
            (json.dumps(normalized.to_dict(), ensure_ascii=False), utc_now_iso()),
        )
    return normalized


def create_scan_run(trigger_type: str, params: dict[str, Any], db_path: Path = DB_PATH) -> int:
    with db_conn(db_path) as conn:
        cur = conn.execute(
            """
            INSERT INTO scan_runs (started_at, status, trigger_type, params_json)
            VALUES (?, 'running', ?, ?)
            """,
            (utc_now_iso(), trigger_type, json.dumps(params, ensure_ascii=False)),
        )
        return int(cur.lastrowid)


def update_scan_run(run_id: int, **fields: Any) -> None:
    if not fields:
        return
    keys = []
    vals: list[Any] = []
    for k, v in fields.items():
        keys.append(f"{k}=?")
        vals.append(v)
    vals.append(run_id)
    with db_conn() as conn:
        conn.execute(f"UPDATE scan_runs SET {', '.join(keys)} WHERE id=?", vals)


def finish_scan_run(run_id: int, status: str, message: str = "") -> None:
    update_scan_run(run_id, status=status, message=message, finished_at=utc_now_iso())


def add_scan_error(run_id: int, message: str, code: str | None = None, stage: str | None = None) -> None:
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO scan_run_errors (run_id, code, stage, message, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (run_id, code, stage, message, utc_now_iso()),
        )


def upsert_stock_cache(items: list[dict[str, Any]]) -> None:
    if not items:
        return
    now = utc_now_iso()
    with db_conn() as conn:
        conn.executemany(
            """
            INSERT INTO stock_cache (code, name, market_cap_hkd, last_price, last_kline_date, updated_at)
            VALUES (:code, :name, :market_cap_hkd, :last_price, :last_kline_date, :updated_at)
            ON CONFLICT(code) DO UPDATE SET
              name=COALESCE(excluded.name, stock_cache.name),
              market_cap_hkd=COALESCE(excluded.market_cap_hkd, stock_cache.market_cap_hkd),
              last_price=COALESCE(excluded.last_price, stock_cache.last_price),
              last_kline_date=COALESCE(excluded.last_kline_date, stock_cache.last_kline_date),
              updated_at=excluded.updated_at
            """,
            [{**it, "updated_at": now} for it in items],
        )


def insert_signal(signal: dict[str, Any]) -> bool:
    payload = {
        "run_id": signal.get("run_id"),
        "strategy_id": signal.get("strategy_id") or "breakout",
        "code": signal.get("code"),
        "name": signal.get("name"),
        "signal_date": signal.get("signal_date"),
        "market_cap_hkd": signal.get("market_cap_hkd"),
        "close_price": signal.get("close_price"),
        "breakout_level": signal.get("breakout_level"),
        "breakout_pct": signal.get("breakout_pct"),
        "volume": signal.get("volume"),
        "avg_volume": signal.get("avg_volume"),
        "volume_ratio": signal.get("volume_ratio"),
        "range_pct": signal.get("range_pct"),
        "consolidation_days": signal.get("consolidation_days"),
        "reason_json": signal.get("reason_json"),
        "metrics_json": signal.get("metrics_json"),
        "created_at": utc_now_iso(),
    }
    with db_conn() as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO signals (
              run_id, strategy_id, code, name, signal_date, market_cap_hkd, close_price,
              breakout_level, breakout_pct, volume, avg_volume, volume_ratio,
              range_pct, consolidation_days, reason_json, metrics_json, created_at
            ) VALUES (
              :run_id, :strategy_id, :code, :name, :signal_date, :market_cap_hkd, :close_price,
              :breakout_level, :breakout_pct, :volume, :avg_volume, :volume_ratio,
              :range_pct, :consolidation_days, :reason_json, :metrics_json, :created_at
            )
            """,
            payload,
        )
        return cur.rowcount > 0


def list_signals(
    limit: int = 200,
    code: str | None = None,
    days: int | None = None,
    anchor_date: str | None = None,
    strategy_id: str | None = None,
) -> list[dict[str, Any]]:
    """
    days = 最近 N 個「交易日」（以最後交易日為基準，週末/假期唔會計做一日）。
    anchor_date = 基準交易日 YYYY-MM-DD；由 app.py 用 free_data.latest_completed_trade_date() 傳入。
    如果冇傳 anchor_date，就退回用 DB 入面最新 signal_date 或香港今日。
    """
    q = "SELECT * FROM signals"
    where = []
    args: list[Any] = []
    if code:
        where.append("code=?")
        args.append(code)
    if strategy_id:
        where.append("strategy_id=?")
        args.append(strategy_id)
    if days is not None and days > 0:
        from datetime import date as _date, datetime as _datetime, timedelta as _timedelta

        anchor: _date | None = None
        if anchor_date:
            try:
                anchor = _datetime.strptime(str(anchor_date)[:10], "%Y-%m-%d").date()
            except Exception:
                anchor = None
        if anchor is None:
            # 後備：用 DB 最近一站信號日做基準（比日曆日更貼近交易日）
            try:
                with db_conn() as conn:
                    row = conn.execute("SELECT MAX(signal_date) AS d FROM signals").fetchone()
                if row and row["d"]:
                    anchor = _datetime.strptime(str(row["d"])[:10], "%Y-%m-%d").date()
            except Exception:
                anchor = None
        if anchor is None:
            try:
                from zoneinfo import ZoneInfo
                anchor = _datetime.now(ZoneInfo("Asia/Hong_Kong")).date()
            except Exception:
                anchor = _date.today()
        cutoff = (anchor - _timedelta(days=days - 1)).isoformat()
        where.append("signal_date >= ?")
        args.append(cutoff)
    if where:
        q += " WHERE " + " AND ".join(where)
    q += " ORDER BY signal_date DESC, id DESC LIMIT ?"
    args.append(limit)
    with db_conn() as conn:
        rows = conn.execute(q, args).fetchall()
    return [dict(r) for r in rows]


def get_latest_run() -> dict[str, Any] | None:
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def list_runs(limit: int = 20) -> list[dict[str, Any]]:
    with db_conn() as conn:
        rows = conn.execute("SELECT * FROM scan_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]


def get_run_errors(run_id: int, limit: int = 100) -> list[dict[str, Any]]:
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scan_run_errors WHERE run_id=? ORDER BY id DESC LIMIT ?",
            (run_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def get_recent_signal_dates(
    code: str, days: int = 30, strategy_id: str | None = None
) -> list[str]:
    q = "SELECT signal_date FROM signals WHERE code=?"
    args: list[Any] = [code]
    if strategy_id:
        q += " AND strategy_id=?"
        args.append(strategy_id)
    q += " ORDER BY signal_date DESC LIMIT ?"
    args.append(days)
    with db_conn() as conn:
        rows = conn.execute(q, args).fetchall()
    return [r["signal_date"] for r in rows]


# ---------------------------------------------------------------------------
# 規則策略（由 rules.xlsx 匯入）
# ---------------------------------------------------------------------------
def replace_strategies(strategies: list[dict[str, Any]]) -> None:
    """整批覆寫 strategies / strategy_rules（策略 dict 需含 conditions）。"""
    now = utc_now_iso()
    with db_conn() as conn:
        conn.execute("DELETE FROM strategy_rules")
        conn.execute("DELETE FROM strategies")
        for st in strategies:
            conn.execute(
                """
                INSERT INTO strategies (id, name, enabled, group_logic, cooldown_days, note, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(st["id"]),
                    st.get("name") or st["id"],
                    1 if st.get("enabled", True) else 0,
                    (st.get("group_logic") or "OR").upper(),
                    int(st.get("cooldown_days", 5) or 0),
                    st.get("note") or "",
                    now,
                ),
            )
            for cond in st.get("conditions", []):
                conn.execute(
                    """
                    INSERT INTO strategy_rules
                      (strategy_id, group_key, seq, rule_type, params_json, enabled, note, row_no)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(st["id"]),
                        cond.get("group_key") or "A",
                        int(cond.get("seq", 0) or 0),
                        cond["rule_type"],
                        json.dumps(cond.get("params") or {}, ensure_ascii=False),
                        1 if cond.get("enabled", True) else 0,
                        cond.get("note") or "",
                        cond.get("row_no"),
                    ),
                )


def list_strategy_records() -> list[dict[str, Any]]:
    """回傳策略 + 條件（params 已解析成 dict），按策略 id、條件 seq 排序。"""
    with db_conn() as conn:
        st_rows = conn.execute("SELECT * FROM strategies ORDER BY id").fetchall()
        cond_rows = conn.execute(
            "SELECT * FROM strategy_rules ORDER BY strategy_id, group_key, seq, id"
        ).fetchall()
    by_strategy: dict[str, list[dict[str, Any]]] = {}
    for r in cond_rows:
        try:
            params = json.loads(r["params_json"] or "{}")
        except Exception:
            params = {}
        by_strategy.setdefault(r["strategy_id"], []).append(
            {
                "group_key": r["group_key"],
                "seq": r["seq"],
                "rule_type": r["rule_type"],
                "params": params,
                "enabled": bool(r["enabled"]),
                "note": r["note"] or "",
                "row_no": r["row_no"],
            }
        )
    out: list[dict[str, Any]] = []
    for r in st_rows:
        out.append(
            {
                "id": r["id"],
                "name": r["name"] or r["id"],
                "enabled": bool(r["enabled"]),
                "group_logic": (r["group_logic"] or "OR").upper(),
                "cooldown_days": int(r["cooldown_days"] or 0),
                "note": r["note"] or "",
                "conditions": by_strategy.get(r["id"], []),
            }
        )
    return out


def get_rules_meta() -> dict[str, Any]:
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM rules_meta WHERE id=1").fetchone()
    if not row:
        return {
            "source_path": None,
            "file_mtime": None,
            "imported_at": None,
            "last_error": None,
        }
    last_err = None
    if row["last_error"]:
        try:
            last_err = json.loads(row["last_error"])
        except Exception:
            last_err = {"errors": [str(row["last_error"])]}
    return {
        "source_path": row["source_path"],
        "file_mtime": row["file_mtime"],
        "imported_at": row["imported_at"],
        "last_error": last_err,
    }


_UNSET = object()


def set_rules_meta(
    source_path: Any = _UNSET,
    file_mtime: Any = _UNSET,
    imported_at: Any = _UNSET,
    last_error: Any = _UNSET,
) -> None:
    """更新 rules_meta；未傳入（或 _UNSET）嘅欄位保留原值；last_error=None 代表清除錯誤。"""
    cur = get_rules_meta()
    src = cur["source_path"] if source_path is _UNSET else source_path
    mt = cur["file_mtime"] if file_mtime is _UNSET else file_mtime
    imp = cur["imported_at"] if imported_at is _UNSET else imported_at
    if last_error is _UNSET:
        err = cur["last_error"]
    elif last_error is None:
        err = None
    else:
        err = last_error
    err_txt = None if err is None else (
        err if isinstance(err, str) else json.dumps(err, ensure_ascii=False)
    )
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO rules_meta (id, source_path, file_mtime, imported_at, last_error)
            VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
              source_path=excluded.source_path,
              file_mtime=excluded.file_mtime,
              imported_at=excluded.imported_at,
              last_error=excluded.last_error
            """,
            (src, mt, imp, err_txt),
        )


def save_scan_candidates(run_id: int, candidates: list[dict[str, Any]]) -> None:
    """先將市值篩選出嚟嘅股票代號落地，再進行日線下載。"""
    if not candidates:
        return
    now = utc_now_iso()
    with db_conn() as conn:
        conn.executemany(
            """
            INSERT OR IGNORE INTO scan_candidates
              (run_id, code, name, market_cap_hkd, status, error, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'pending', NULL, ?, ?)
            """,
            [
                (
                    run_id,
                    item["code"],
                    item.get("name", ""),
                    item.get("market_cap_hkd"),
                    now,
                    now,
                )
                for item in candidates
            ],
        )


def update_candidate_status(
    run_id: int, code: str, status: str, error: str | None = None
) -> None:
    with db_conn() as conn:
        conn.execute(
            """
            UPDATE scan_candidates SET status=?, error=?, updated_at=?
            WHERE run_id=? AND code=?
            """,
            (status, error, utc_now_iso(), run_id, code),
        )


def get_run_candidates(run_id: int, limit: int = 2000) -> list[dict[str, Any]]:
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM scan_candidates WHERE run_id=? ORDER BY id LIMIT ?",
            (run_id, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def candidate_status_counts(run_id: int) -> dict[str, int]:
    """某次掃描各候選狀態數量（cached / downloaded / stale / failed / pending）。"""
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS c FROM scan_candidates WHERE run_id=? GROUP BY status",
            (run_id,),
        ).fetchall()
    return {str(r["status"] or ""): int(r["c"] or 0) for r in rows}


def list_signals_by_run(run_id: int) -> list[dict[str, Any]]:
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM signals WHERE run_id=? ORDER BY strategy_id, code", (run_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def list_signals_by_date(signal_date: str, strategy_id: str | None = None) -> list[dict[str, Any]]:
    q = "SELECT * FROM signals WHERE signal_date=?"
    args: list[Any] = [signal_date]
    if strategy_id:
        q += " AND strategy_id=?"
        args.append(strategy_id)
    q += " ORDER BY strategy_id, code"
    with db_conn() as conn:
        rows = conn.execute(q, args).fetchall()
    return [dict(r) for r in rows]


def add_notification_log(
    trade_date: str | None,
    run_id: int | None,
    channel: str,
    status: str,
    error: str | None = None,
    message_preview: str | None = None,
) -> None:
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO notification_log
              (created_at, trade_date, run_id, channel, status, error, message_preview)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                utc_now_iso(),
                trade_date,
                run_id,
                channel or "telegram",
                status,
                error,
                (message_preview or "")[:800] or None,
            ),
        )


def list_notification_logs(limit: int = 20) -> list[dict[str, Any]]:
    with db_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM notification_log ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]
