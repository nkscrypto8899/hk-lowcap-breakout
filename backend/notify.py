# -*- coding: utf-8 -*-
"""
通知層：每日訊號摘要格式化 + Telegram 發送。

環境變數：
  TELEGRAM_BOT_TOKEN  BotFather 取得嘅 bot token
  TELEGRAM_CHAT_ID    接收訊息嘅 chat id（多個可用逗號分隔）

設計成可擴充：日後要加 WhatsApp／其他渠道，只需再實作一個 notifier class
（同樣有 .send(text) -> SendResult），daily_job 經 get_notifier() 取得。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Sequence

TELEGRAM_API = "https://api.telegram.org"
MAX_MESSAGE_CHARS = 4000


class NotifyError(RuntimeError):
    """通知層錯誤。"""


class _HttpPostError(Exception):
    def __init__(self, status: int | None, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.retry_after = retry_after


@dataclass
class SendResult:
    ok: bool
    channel: str = "telegram"
    sent_chunks: int = 0
    message_ids: list[int] = field(default_factory=list)
    skipped: bool = False
    config_missing: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# 格式化工具
# ---------------------------------------------------------------------------
def _num(v: Any, default: float | None = None) -> float | None:
    if v is None or v == "":
        return default
    try:
        f = float(v)
        return f if f == f else default
    except Exception:
        return default


def fmt_cap_yi(v: Any) -> str:
    n = _num(v)
    if n is None or n <= 0:
        return "-"
    return f"{n / 1e8:.2f} 億"


def fmt_price(v: Any) -> str:
    n = _num(v)
    if n is None:
        return "-"
    txt = f"{n:.3f}".rstrip("0").rstrip(".")
    return txt or "0"


def fmt_pct(v: Any, decimals: int = 1, signed: bool = False) -> str:
    n = _num(v)
    if n is None:
        return "-"
    sign = "+" if signed and n > 0 else ""
    return f"{sign}{n * 100:.{decimals}f}%"


def fmt_turnover_pct(v: Any) -> str:
    n = _num(v)
    if n is None:
        return "-"
    return f"{n * 100:.3f}%"


def fmt_int(v: Any) -> str:
    n = _num(v)
    if n is None:
        return "-"
    return f"{int(round(n)):,}"


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """把長訊息按行切段，每段不超過 limit 字元（Telegram 上限 4096）。"""
    text = str(text or "")
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for line in text.split("\n"):
        # 單行過長：硬切
        while len(line) > limit:
            if cur:
                chunks.append("\n".join(cur))
                cur, cur_len = [], 0
            chunks.append(line[:limit])
            line = line[limit:]
        add_len = len(line) + (1 if cur else 0)
        if cur and cur_len + add_len > limit:
            chunks.append("\n".join(cur))
            cur, cur_len = [line], len(line)
        else:
            cur.append(line)
            cur_len += add_len
    if cur:
        chunks.append("\n".join(cur))
    return [c for c in chunks if c.strip()]


def _signal_line(sig: dict[str, Any]) -> str:
    code = str(sig.get("code") or "")
    name = str(sig.get("name") or "")
    cap = fmt_cap_yi(sig.get("market_cap_hkd"))
    close = fmt_price(sig.get("close_price"))
    details = sig.get("details") if isinstance(sig.get("details"), dict) else {}
    kind = str(details.get("kind") or "")
    strategy_id = str(sig.get("strategy_id") or "")

    parts = [f"• {code}" + (f" {name}" if name else ""), f"市值 {cap}", f"收市 {close}"]

    if strategy_id == "volume_stable" or kind == "volume_stable":
        month = str(details.get("month") or "")
        sd = details.get("stable_days")
        rd = details.get("remaining_days")
        ratio = details.get("stable_ratio")
        outlier = details.get("outlier_days")
        avg_t = details.get("avg_turnover")
        if sd is not None and rd is not None and ratio is not None:
            prefix = f"{month} " if month else ""
            parts.append(f"{prefix}穩定 {int(sd)}/{int(rd)}（{fmt_pct(ratio)}）")
        if outlier is not None:
            parts.append(f"例外 {int(outlier)} 日")
        if avg_t is not None:
            parts.append(f"平均換手 {fmt_turnover_pct(avg_t)}")
        if len(parts) <= 3:
            # 缺少結構化明細（舊訊號）→ 用摘要
            summary = str(sig.get("reason_summary") or "").strip()
            if summary:
                parts.append(summary)
        return "｜".join(parts)

    if strategy_id == "breakout" or kind == "breakout":
        bp = details.get("breakout_pct")
        vr = details.get("volume_ratio")
        rp = details.get("range_pct")
        if bp is not None:
            parts.append(f"突破 {fmt_pct(bp, signed=True)}")
        if vr is not None:
            parts.append(f"量比 {_num(vr, 0.0) or 0.0:.2f}x")
        if rp is not None:
            parts.append(f"振幅 {fmt_pct(rp)}")
        if len(parts) <= 3:
            sub = str(sig.get("metric_sub") or "").strip()
            if sub:
                parts.append(sub)
        return "｜".join(parts)

    # 其他自訂策略：優先用 metric_main / metric_sub / 摘要
    mm = str(sig.get("metric_main") or "").strip()
    ms = str(sig.get("metric_sub") or "").strip()
    if mm:
        parts.append(mm)
    if ms:
        parts.append(ms)
    if len(parts) <= 3:
        summary = str(sig.get("reason_summary") or "").strip()
        if summary:
            parts.append(summary)
    return "｜".join(parts)


def build_daily_message(
    trade_date: str,
    stats: dict[str, Any] | None,
    signals: Sequence[dict[str, Any]],
    dashboard_url: str = "",
) -> str:
    """建立每日 Telegram 摘要（純文字，免 HTML markdown 逃逸問題）。"""
    stats = stats or {}
    sigs = [s for s in (signals or []) if isinstance(s, dict)]
    lines: list[str] = []
    lines.append(f"📊 港股低市值監察｜{trade_date}（交易日）")

    scan_bits: list[str] = []
    cand = _num(stats.get("candidates", stats.get("market_cap_matched_count")))
    if cand is not None:
        scan_bits.append(f"候選 {fmt_int(cand)} 隻")
    detail_bits: list[str] = []
    for key, label in (("cached", "快取"), ("downloaded", "新下載"), ("failed", "失敗")):
        if stats.get(key) is not None or key in stats:
            detail_bits.append(f"{label} {fmt_int(stats.get(key))}")
    stale = _num(stats.get("stale"))
    if stale:
        detail_bits.append(f"日線過舊 {fmt_int(stale)}")
    if detail_bits:
        scan_bits.append("（" + "、".join(detail_bits) + "）")
    if scan_bits:
        lines.append("掃描：" + "".join(scan_bits))

    strat_ids = {str(s.get("strategy_id") or s.get("strategy_name") or "") for s in sigs}
    strat_ids.discard("")
    lines.append(f"新訊號：{len(sigs)} 個" + (f"（{len(strat_ids)} 個策略）" if sigs else ""))

    if not sigs:
        lines.append("今日沒有新訊號。")
    else:
        # 按策略分組（保留首次出現次序）
        groups: dict[str, list[dict[str, Any]]] = {}
        for s in sigs:
            key = str(s.get("strategy_name") or s.get("strategy_id") or "策略")
            groups.setdefault(key, []).append(s)
        for gname, items in groups.items():
            lines.append("")
            lines.append(f"【{gname}】{len(items)} 隻")
            for s in items:
                lines.append(_signal_line(s))

    lines.append("")
    if dashboard_url:
        lines.append(f"🔗 Dashboard：{dashboard_url}")
    else:
        lines.append("🔗 Dashboard：（未設定 HKLC_DASHBOARD_URL）")
    return "\n".join(lines)


def build_failure_message(trade_date: str, error: str, dashboard_url: str = "") -> str:
    lines = [
        f"⚠️ 港股低市值監察｜{trade_date or '今日'} 掃描／通知異常",
        str(error or "未知錯誤")[:1500],
    ]
    if dashboard_url:
        lines.append(f"🔗 Dashboard：{dashboard_url}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Telegram notifier
# ---------------------------------------------------------------------------
def _default_opener(req: urllib.request.Request, timeout: float = 20.0):
    return urllib.request.urlopen(req, timeout=timeout)


class TelegramNotifier:
    channel = "telegram"

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
        *,
        api_base: str = TELEGRAM_API,
        timeout: float = 20.0,
        max_retries: int = 3,
        retry_wait: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        opener: Callable[..., Any] | None = None,
    ):
        token = bot_token if bot_token is not None else os.getenv("TELEGRAM_BOT_TOKEN", "")
        raw_chats = chat_id if chat_id is not None else os.getenv("TELEGRAM_CHAT_ID", "")
        self.bot_token = str(token or "").strip()
        self.chat_ids = [
            c.strip()
            for c in str(raw_chats or "").replace(";", ",").split(",")
            if c.strip()
        ]
        self.api_base = api_base.rstrip("/")
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.retry_wait = max(0.0, float(retry_wait))
        self._sleep = sleep
        self._opener = opener or _default_opener

    @property
    def configured(self) -> bool:
        return bool(self.bot_token and self.chat_ids)

    def _post_once(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = f"{self.api_base}/bot{self.bot_token}/sendMessage"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with self._opener(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            retry_after = None
            desc = body or str(exc)
            try:
                parsed = json.loads(body)
                desc = parsed.get("description") or desc
                retry_after = (parsed.get("parameters") or {}).get("retry_after")
                retry_after = float(retry_after) if retry_after is not None else None
            except Exception:
                pass
            raise _HttpPostError(exc.code, desc, retry_after) from exc
        except Exception as exc:  # 網絡錯誤等
            raise _HttpPostError(None, f"{type(exc).__name__}: {exc}", None) from exc
        try:
            parsed = json.loads(raw)
        except Exception:
            raise _HttpPostError(200, f"Telegram 回應非 JSON：{raw[:200]}", None)
        if not parsed.get("ok"):
            params = parsed.get("parameters") or {}
            retry_after = params.get("retry_after")
            raise _HttpPostError(
                200,
                str(parsed.get("description") or "Telegram API 回傳 ok=false"),
                float(retry_after) if retry_after is not None else None,
            )
        return parsed

    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        last: _HttpPostError | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                return self._post_once(payload)
            except _HttpPostError as exc:
                last = exc
                retryable = (
                    exc.status is None
                    or exc.status == 429
                    or (isinstance(exc.status, int) and exc.status >= 500)
                )
                if not retryable or attempt >= self.max_retries:
                    break
                wait = exc.retry_after if exc.retry_after is not None else self.retry_wait * attempt
                self._sleep(min(max(0.0, float(wait)), 30.0))
        assert last is not None
        raise last

    def send(self, text: str, *, disable_notification: bool = False) -> SendResult:
        if not self.configured:
            return SendResult(
                ok=False,
                channel=self.channel,
                config_missing=True,
                error="未設定 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID",
            )
        chunks = split_message(text)
        if not chunks:
            return SendResult(ok=False, channel=self.channel, error="訊息內容為空")
        sent_chunks = 0
        message_ids: list[int] = []
        try:
            for chat_id in self.chat_ids:
                for chunk in chunks:
                    payload = {
                        "chat_id": chat_id,
                        "text": chunk,
                        "disable_web_page_preview": True,
                    }
                    if disable_notification:
                        payload["disable_notification"] = True
                    res = self._post(payload)
                    sent_chunks += 1
                    msg = res.get("result") or {}
                    if isinstance(msg, dict) and msg.get("message_id") is not None:
                        try:
                            message_ids.append(int(msg["message_id"]))
                        except Exception:
                            pass
        except _HttpPostError as exc:
            return SendResult(
                ok=False,
                channel=self.channel,
                sent_chunks=sent_chunks,
                message_ids=message_ids,
                error=f"Telegram 發送失敗：{exc.message}",
            )
        except Exception as exc:
            return SendResult(
                ok=False,
                channel=self.channel,
                sent_chunks=sent_chunks,
                message_ids=message_ids,
                error=f"Telegram 發送失敗：{type(exc).__name__}: {exc}",
            )
        return SendResult(
            ok=True,
            channel=self.channel,
            sent_chunks=sent_chunks,
            message_ids=message_ids,
        )


def get_notifier(channel: str = "telegram", **kwargs: Any):
    ch = (channel or "telegram").strip().lower()
    if ch == "telegram":
        return TelegramNotifier(**kwargs)
    raise ValueError(f"不支援嘅通知渠道：{channel}")


def send_test(notifier: Any | None = None) -> SendResult:
    n = notifier or get_notifier()
    return n.send("✅ 港股低市值監察：Telegram 測試訊息（設定正確）")
