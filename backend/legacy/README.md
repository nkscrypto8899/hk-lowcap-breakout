# Legacy：Futu OpenD 數據層（已停用，只作保留備份）

`futu_client.py` 是舊版使用 Futu OpenD / Futu 歷史 K 線額度的數據層，**現在 app / scanner / prewarm 已完全不再 import 佢**，`requirements.txt` 也不再要求 `futu-api`。

- 新數據層：`backend/free_data.py`（HKEX 官方名單 + 騰訊行情 + 騰訊日線 × 新浪 qfq 因子／東方財富）
- 舊 `data/cache/HK_xxxxx_3y.csv` 仍然可讀（`free_data.normalize_cache_df` 會自動補欄位）；`prewarm.py` 會用免費來源把舊快取更新為最新交易日。
- 保留此檔只為日後參考 Futu 欄位對照，如不需要可整過 `legacy/` 刪除。
