from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import db
import free_data as fd
import rules.service as rules_service
from config import CACHE_DIR, Settings
from scanner import run_scan

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"

_scheduler = BackgroundScheduler(timezone="Asia/Hong_Kong")
_scan_lock = asyncio.Lock()
_progress: dict[str, Any] = {
    "running": False,
    "stage": "",
    "message": "",
    "done": 0,
    "total": 0,
    "run_id": None,
    "updated_at": "",
}


def _scheduled_scan() -> None:
    settings = db.get_settings()
    if not settings.auto_scan_enabled:
        return
    try:
        run_scan(settings, trigger_type="scheduled")
    except Exception:
        pass


def _configure_scheduler(settings: Settings) -> None:
    try:
        _scheduler.remove_all_jobs()
    except Exception:
        pass
    if settings.auto_scan_enabled:
        _scheduler.add_job(
            _scheduled_scan,
            CronTrigger(
                hour=settings.scan_hour,
                minute=settings.scan_minute,
                timezone=settings.timezone,
                day_of_week="mon-fri",
            ),
            id="daily-scan",
            replace_existing=True,
        )


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    settings = db.get_settings()
    try:
        rules_service.ensure_rules(settings=settings)
    except Exception:
        pass
    _configure_scheduler(settings)
    if not _scheduler.running:
        _scheduler.start()
    yield
    try:
        _scheduler.shutdown(wait=False)
    except Exception:
        pass


app = FastAPI(title="HK Low-Cap Breakout Screener", lifespan=lifespan)


class SettingsPayload(BaseModel):
    settings: dict[str, Any]


class ScanPayload(BaseModel):
    trigger_type: str = "manual"


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    settings = db.get_settings()
    info = fd.health_info(settings)
    return {"ok": True, **info}


@app.get("/api/settings")
def api_get_settings() -> dict[str, Any]:
    return {"ok": True, "settings": db.get_settings().to_dict()}


@app.post("/api/settings")
def api_save_settings(payload: SettingsPayload) -> dict[str, Any]:
    try:
        settings = Settings.from_dict(payload.settings)
        saved = db.save_settings(settings)
        _configure_scheduler(saved)
        return {"ok": True, "settings": saved.to_dict()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/progress")
def api_progress() -> dict[str, Any]:
    return {"ok": True, "progress": _progress}


@app.post("/api/scan")
async def api_scan(payload: ScanPayload | None = None) -> dict[str, Any]:
    trigger = (payload.trigger_type if payload else "manual") or "manual"
    if _progress["running"]:
        return {"ok": False, "error": "已有掃描正在進行", "progress": _progress}

    async with _scan_lock:
        settings = db.get_settings()
        _progress.update(
            {
                "running": True,
                "stage": "start",
                "message": "準備掃描...",
                "done": 0,
                "total": 0,
                "run_id": None,
                "updated_at": "now",
            }
        )

        def on_progress(info: dict[str, Any]) -> None:
            _progress.update(info)
            _progress["running"] = True
            _progress["updated_at"] = "now"

        try:
            result = await asyncio.to_thread(run_scan, settings, trigger, on_progress)
        finally:
            _progress["running"] = False
            _progress["updated_at"] = "done"

    if result.get("error"):
        return {"ok": False, **result}
    return {"ok": True, **result}


@app.get("/api/signals")
def api_signals(
    limit: int = 200,
    code: str | None = None,
    days: int | None = None,
    strategy_id: str | None = None,
) -> dict[str, Any]:
    # 以最後完成交易日做「最近 N 日」嘅基準，週末/假期唔會令「今日」變成 0
    try:
        anchor = fd.latest_completed_trade_date()
    except Exception:
        anchor = None
    return {
        "ok": True,
        "signals": db.list_signals(
            limit=limit, code=code, days=days, anchor_date=anchor, strategy_id=strategy_id
        ),
    }


@app.get("/api/rules")
def api_rules() -> dict[str, Any]:
    # 檔案有更新（mtime 改變）會自動匯入；有錯會保留上一版有效規則
    try:
        rules_service.ensure_rules()
    except Exception:
        pass
    return {"ok": True, **rules_service.get_rules_payload()}


def _rules_action_response(res: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in res.items() if k != "ok"}
    out["reloaded"] = bool(res.get("reloaded"))
    out["errors"] = list(res.get("errors") or [])
    out["warnings"] = list(res.get("warnings") or [])
    out["rules"] = rules_service.get_rules_payload()
    return {"ok": True, **out}


@app.post("/api/rules/reload")
def api_rules_reload() -> dict[str, Any]:
    res = rules_service.reload_from_excel()
    if res.get("fatal"):
        raise HTTPException(status_code=400, detail=res.get("error") or "無法讀取 rules.xlsx")
    return _rules_action_response(res)


@app.get("/api/rules/template")
def api_rules_template() -> Response:
    data = rules_service.template_bytes()
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="rules_template.xlsx"'},
    )


@app.get("/guide")
def rules_guide() -> FileResponse:
    guide_path = BASE_DIR / "rules_guide.html"
    if not guide_path.exists():
        raise HTTPException(status_code=404, detail="找不到規則使用指南")
    return FileResponse(
        guide_path,
        media_type="text/html; charset=utf-8",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/api/rules/upload")
async def api_rules_upload(request: Request) -> dict[str, Any]:
    body = await request.body()
    if len(body) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="檔案太大（上限 5MB）")
    res = rules_service.upload_excel_bytes(body)
    return _rules_action_response(res)


@app.get("/api/runs")
def api_runs(limit: int = 20) -> dict[str, Any]:
    return {"ok": True, "runs": db.list_runs(limit=limit)}


@app.get("/api/runs/{run_id}/errors")
def api_run_errors(run_id: int, limit: int = 100) -> dict[str, Any]:
    return {"ok": True, "errors": db.get_run_errors(run_id, limit)}


@app.get("/api/kline/{code}")
def api_kline(code: str) -> dict[str, Any]:
    try:
        df = fd.load_cached_kline(code, CACHE_DIR)
    except Exception:
        df = None
    if df is None or df.empty:
        raise HTTPException(status_code=404, detail="找不到本機日線快取，請先掃描或執行 prewarm.py")
    return {"ok": True, "code": fd.code_to_hk(code), "rows": len(df), "data": json.loads(df.to_json(orient="records"))}


@app.get("/")
def index() -> FileResponse:
    # 前端每次都讀取最新的 index.html，避免瀏覽器快取舊版畫面（改完 frontend 後刷新就見到）
    return FileResponse(
        FRONTEND_DIR / "index.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache", "Expires": "0"},
    )


app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8000)
