# -*- coding: utf-8 -*-
"""命令列掃描（不開 Dashboard）。免費數據來源，不需要 Futu OpenD／不消耗 Futu 額度。"""
import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import db
from scanner import run_scan

settings = db.get_settings()
if len(sys.argv) > 1 and sys.argv[1].isdigit():
    settings.max_candidates_per_scan = int(sys.argv[1])

print("開始掃描；主板市值上限 (HKD):", settings.max_market_cap_hkd, "；免費日線來源:", settings.data_source_order)


def _progress(info: dict) -> None:
    msg = str(info.get("message", ""))
    if info.get("stage") in ("universe", "data_source", "done", "error") or msg.startswith("步驟 1 完成"):
        print(f"[{info.get('stage')}] {msg}")


result = run_scan(settings, trigger_type="cli", on_progress=_progress)
print("結果:", result)
