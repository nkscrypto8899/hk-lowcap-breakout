# HK Low-Cap Breakout Screener（免費數據版）

本機 Web Dashboard：**唔使用 Futu OpenD、唔消耗 Futu 歷史 K 線額度**，以免費數據源掃描**香港主板正股**（已排除創業板 GEM、牛熊證、窩輪、ETF、REITs、人民幣櫃台及臨時買賣代碼）。掃描條件已改為**可擴展規則引擎**：條件寫在 `data/rules.xlsx`（「策略」＋「條件」工作表），可隨時加減條件或新增策略，唔使改程式；預設策略為「低市值橫行突破」。

> 數據層技術源自 skill `hk-stock-daily-data`（HKEX 名單、騰訊行情、騰訊原始日線 × 新浪 qfq 因子、東方財富斷路器、OHLC envelope 修正、CJK 圖表注意事項）。

## 1) 前置要求

- Windows / macOS / Linux；Python 3.10+（實測 Windows + Python 3.14.3）
- 可連網到 HKEX、騰訊 `qt.gtimg.cn` / `web.ifzq.gtimg.cn`、新浪 `finance.sina.com.cn`
- **不需要** Futu OpenD、Futu 帳戶或 `futu-api`；已從 `requirements.txt` 移除

## 2) 安裝

```powershell
cd "C:\Users\Admin\Desktop\OpenCode Work\hk-lowcap-breakout\backend"
python -m pip install -r requirements.txt
```

套件：`fastapi`、`uvicorn`、`pandas`、`apscheduler`、`python-dateutil`、`curl_cffi`、`akshare`、`openpyxl`（讀 HKEX xlsx）。

## 3) 啟動

- 最簡單：雙擊 `start.bat`（或 `install_and_run.ps1`），然後開 `http://127.0.0.1:8000`
- 或手動：

```powershell
cd "C:\Users\Admin\Desktop\OpenCode Work\hk-lowcap-breakout\backend"
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

- 只想命令行掃描（唔開 Dashboard）：雙擊 `scan_cli.bat`，或 `python backend\scan_now.py`（可加數字限制候選數量，例如 `python backend\scan_now.py 20`）。

## 4) 免費數據源架構

| 步驟 | 來源 | 技術細節 |
|---|---|---|
| 主板正股名單 | HKEX 官方每日「List of Securities」`ListOfSecurities.xlsx` | 只保留 `Category=Equity`、`Sub-Category=Equity Securities (Main Board)`、`Trading Currency=HKD`，剔除 `029xx` 舊股／供股權／臨時代碼；約 **2,442 隻**。快取：`data/reference/ListOfSecurities.xlsx`、`data/universe_hkex_main_board.csv`（8 小時內重用；網絡失敗自動用最後成功名單） |
| 行情／市值快照 | 騰訊 `https://qt.gtimg.cn/q=hk00021,hk00022,...` | 每批最多約 60 隻、GBK 解碼；取最新價、成交額、總市值（欄位 45 × 1e8 HKD）、流通市值、每手股數、中文名；0–3 億市值約 **720 隻**（2026-12-18 收市快照） |
| 日線 OHLCV（前復權 qfq） | 主：東方財富 `push2his` kline（`curl_cffi` `impersonate="chrome"`）；備援：**騰訊原始日線 × 新浪 qfq 因子** | 每隻股票只抓設定的 3 年；騰訊原始日線畀 OHLCV，新浪 `https://finance.sina.com.cn/stock/hkstock/{code}/qfq.js` 畀 qfq 因子（`merge_asof` 向後填）。**直接抓 qfq.js**，唔經 AKShare `stock_hk_daily`（該函數用 py_mini_racer V8 解碼，慢 2–4 秒／隻且多線程會 crash） |
| 成交額 | 免費備援預設**不抓**（OHLCV 已足夠突破篩選） | 如需要，`Settings.fetch_amount=True` 先額外抓新浪未復權日線 `amount`；東方財富本身有成交額及換手率 |
| 最後交易日 | 騰訊 00700 日線實際日期 | HKT 16:10 後計當日；網絡失敗用工作日推算；有 10 分鐘 cache |

### 日線來源順序（可在設定頁選）

1. `tencent_sina`（**預設**，最穩定）：騰訊原始日線 1 個請求 + 新浪 qfq.js 1 個請求；唔受東方財富限流影響。
2. `eastmoney,tencent_sina`：東方財富優先（1 個請求、有換手率）；連續 `em_breaker` 隻網絡失敗即停用主來源，餘下全部走備援（東方財富實測連續抓約 75 隻後會被 IP 限流 `curl (56) Connection closed abruptly`）。
3. `eastmoney`：只用東方財富（被限流時該批會失敗）。

> 為何唔用純新浪 `stock_hk_daily(adjust="qfq")`？新浪原始 OHLC 在個別日期有壞行（例：03692 2025-11-19 low > open；09992 2026-09-04 low > close），乘因子後仍錯；「騰訊原始日線 × 新浪因子」可避開，而且騰訊 `fqkline/get?...qfq` 對港股實測無效（只回原始 `day`）。

### 快取格式（兼容舊 Futu cache）

`data/cache/HK_xxxxx_3y.csv`，編碼 `utf-8-sig`，欄位：

```
code,name,time_key,open,close,high,low,volume,turnover,change_rate,date,amount,amplitude,change,source
```

- `turnover` 沿用舊 Futu cache 語意 = **成交額（HKD）**，等於 `amount`；`change_rate` = 漲跌幅 %
- `source`：`tencent_sina_qfq`、`eastmoney_qfq`、舊檔自動標 `futu_legacy`
- 舊 Futu cache 可直接讀（`free_data.normalize_cache_df` 自動補 `amount/amplitude/change/source`），無需重新下載
- 只會為**市值命中嘅候選**準備日線；快取最後日期早於「預期最後交易日」才重新下載
- 停牌股票：騰訊日線唔會補零成交行，最後日期會早於預期交易日 → 掃描會標記 `stale` 並略過訊號，唔會用舊數據出過時訊號
- 價格清洗：任何來源如 `high < max(open,close)` 或 `low > min(open,close)`，自動 envelope 修正 high/low 並重算 amplitude（open/close 不變）

### 已預熱快取

本次已用 `prewarm.py --workers 4` 以免費來源預熱／更新 0–3 億市值候選：**720 / 720 隻完成、0 失敗、耗時 123 秒**，全部 `source=tencent_sina_qfq`。其中 666 隻最新日線到 2026-12-18；54 隻最後交易日較早（停牌／期間無成交，掃描時會標記 `stale` 並略過訊號）。`data/cache/` 共 729 個檔（含 9 個已不在主板名單的舊 Futu cache 備份）、約 57.7 MB、510,780 行；詳見 `data/cache_stats.json`。

## 5) 使用流程

1. 首次使用可先在 `backend` 目錄執行預熱（見下節），令之後每次掃描只需讀本機快取（720 隻全快取實測約 42 秒，主要時間用於讀 720 個 CSV 及騰訊行情快照；有新股／過期才下載）。
2. 到 Dashboard「**規則**」分頁查看／修改掃描條件：可直接改 `data/rules.xlsx`（「策略」＋「條件」工作表）後按「重新載入 rules.xlsx」，或按「上傳 Excel」／「下載 Excel 範本」。頂部會顯示「免費數據源（免 Futu）」及「日線快取：N 隻（至 YYYY-MM-DD）」。
3. 點「手動掃描」。系統會：
   - 下載 HKEX 官方主板名單 + 騰訊行情快照（約 8 秒）
   - 用所有啟用策略的 **snapshot 條件**（市值／股價／成交額）預篩候選代碼；只有需要日線的股票才讀取／下載日線
   - 逐隻讀取 `data/cache/`；只有缺少或過期才用免費來源下載（同一輪掃描共用東方財富斷路器）
   - 對每隻股票執行各策略的完整條件集，命中按策略寫入 signals（附 `strategy_id`、`metrics_json`）
4. 結果在 Dashboard「今日/最近訊號」顯示，可按**策略**及**最近 N 個交易日出 SIGNAL** 篩選；按代號可彈出畫中畫陰陽燭圖。「股價圖」分頁可輸入 `HK.00700` 或 `00700` 查看快取日線。

### Dashboard 介面功能

- **深色模式**：右上角「🌙 深色模式」按鈕可切換深色／淺色，選擇會儲存在瀏覽器 `localStorage`（key `hklc_theme`），下次開啟自動沿用；首次開啟亦會跟隨系統 `prefers-color-scheme`。股價圖（包括畫中畫）會按主題重繪。
- **按代號彈出畫中畫股價圖**：在「突破訊號」表格直接按藍色底線嘅代號（例如 `HK.03913`），即時彈出一個可拖動嘅 floating 視窗，顯示該股 3 年日線**陰陽燭（K 線，紅升綠跌）＋成交量柱**（讀本機快取，唔使重新輸入代號／唔使切去「股價圖」分頁）。可按右上 `✕` 或 `Esc` 關閉；拖動標題列可移動位置。若該股無本機日線快取，視窗會顯示提示，先執行掃描或 `python prewarm.py`。
- **圖表操作（畫中畫與「股價圖」分頁共用）**：滑鼠滾輪在圖上縮放時間軸（以上游標位置為錨點）、按住圖表左右拖曳平移、雙擊或按「重設」還原預設範圍（約 88 支／主圖 171 支）；標題列有 `＋`（放大）、`－`（縮小）、`重設` 按鈕。滑鼠移到蠟燭上會顯示十字線、當日開／高／低／收、升跌幅及**成交量數字（股）**；字體同股價刻度會按畫布實際顯示比例放大（畫中畫約 14–15px）。深色模式切換時會保留目前縮放範圍並按主題重繪。
- **訊號天數篩選**：「突破訊號」卡片右上「顯示最近幾個交易日出 SIGNAL」下拉式選單，可選最後交易日／最近 3、5、7、14（預設）、30、60、90 個交易日或全部。前端會向 `GET /api/signals?limit=200&days=N` 傳入天數，後端以**最後完成交易日**（騰訊 00700 日線實際日期，週末／假期唔當一日）做基準計 cutoff（`signal_date >= cutoff`）；選「全部」時不帶 `days` 參數。切換即時更新，無需重新掃描。例如今日係週末、最後交易日係 2026-12-18，揀「最後交易日」(`days=1`) 仍會顯示 12-18 嘅訊號。

## 6) 可擴展規則系統（`data/rules.xlsx`）

- 市場範圍固定為**香港主板正股**（HKEX `Equity Securities (Main Board)`, HKD；排除 GEM、牛熊證、窩輪、ETF、REITs、人民幣櫃台、029xx 臨時代碼）。
- 規則檔：`data/rules.xlsx`（沒有會自動由現有設定生成；DB 為實際執行來源，Excel 改完重新載入即匯入）。亦可用環境變數 `HKLC_RULES_PATH` 指向其他檔案。
- **「策略」工作表**：每行一個策略：`策略ID / 策略名稱 / 啟用(Y/N) / 組間邏輯(OR 或 AND) / 冷卻期(日) / 備註`。每次掃描會執行所有「啟用」策略，各策略冷卻期獨立計算。
- **「條件」工作表**：每行一個條件：`策略ID / 組別 / 順序 / 條件類型 / 參數 / 啟用(Y/N) / 備註`。
  - 同一策略、同一「組別」內全部條件都要通過（AND）；不同組別按策略的「組間邏輯」OR（任何一組通過）或 AND（所有組別通過）組合。
  - 參數寫法 `key=value; key=value`（分號／全形分號／換行分隔）；百分比接受 `15%` 或 `0.15`；金額接受 `3億`、`500萬` 或千分位數字。
- **「說明」工作表**：列出可用條件類型、參數、預設值、單位及例子。
- 匯入時逐行驗證；有錯會**保留上一版有效規則**，並在「規則」分頁／API 回傳列出第幾行、哪個欄位有問題。檔案 mtime 有更新時，下次 `GET /api/rules` 或掃描前會自動匯入。
- 升級舊 DB 時，會用當時 SQLite `settings` 的掃描條件（包括你改過的值）自動生成預設 `breakout` 策略並產生 `rules.xlsx`；舊 signals 紀錄自動標 `strategy_id='breakout'`，`signals` 唯一鍵改為 `(code, signal_date, strategy_id)`。

### 內置條件類型

| 條件類型 | 需要數據 | 參數（預設） | 說明 |
|---|---|---|---|
| `market_cap` | 行情快照 | `min=0; max=300000000` | 總市值 HKD 範圍；`max=0` 不限 |
| `price_range` | 行情快照 | `min=0; max=0` | 現價 HKD 範圍；`max=0` 不限 |
| `turnover_min` | 行情快照 | `min=0` | 當日成交額下限；`min=0` 不限 |
| `breakout` | 日線 | `consolidation_days=20; range_pct_max=15%; breakout_buffer_pct=1%; volume_lookback_days=20; volume_multiplier=2` | 橫行盤整 + 放量向上突破（原邏輯） |
| `momentum` | 日線 | `days=20; min_pct=10%; max_pct=0` | 最新收市相對 N 個交易日前升跌幅；`max_pct=0` 不限 |
| `volume_spike` | 日線 | `lookback_days=20; min_ratio=2; max_ratio=0` | 最新成交量相對前 N 日平均倍數；`max_ratio=0` 不限 |
| `volume_stability` | 行情快照 + 日線 | `lookback_months=1; include_current_month=N; drop_lowest_days=2; deviation_pct=30%; min_stable_ratio=60%; max_outlier_days=5; min_days_per_month=10` | 成交量穩定（每日成交量水平）：以每個曆月 1 號至最後交易日計，先撇除成交量最低 `drop_lowest_days` 日，再用剩餘交易日中位成交量做水平；每日成交量在中位數 ±`deviation_pct` 內視為穩定日，要求穩定日 ≥ `min_stable_ratio` 且例外日 ≤ `max_outlier_days`。 |
| `avg_turnover` | 行情快照 + 日線 | `lookback_months=1; include_current_month=N; min_avg_pct=0.05%; max_avg_pct=0.12%; min_days_per_month=10` | 每月平均換手率 =（該月總成交量 ÷ 該月交易日數）÷ 已發行總股本；下限**嚴格 `>`** `min_avg_pct`（等於 0.05% 不通過），上限 `max_avg_pct`（0=不限）。用全部交易日計。 |

> 已預設加入 `volume_stable` 策略：市值 **0–50 億** + `volume_stability`（每日水平穩定）+ `avg_turnover`（每月平均換手率嚴格 >0.05%、上限 0.12%）。用 01851 對照：2026-11 平均換手率 0.080% 且 18/19 日穩定（例外 1 日）→ 通過；2026-10 平均 0.160%、穩定比例低 → 不通過。
>
> 詳細教學（改參數、整新策略、所有 params、常見錯誤）：Dashboard「規則」分頁按「**使用教學**」或打開 `hk-lowcap-breakout/rules_guide.html`。

### 新增條件／策略

- **用現有條件類型加新策略／改門檻**：只需改 Excel，例如新增 `momentum20` 策略：條件 `momentum` 配合 `days=20; min_pct=10%; max_pct=0`，按「重新載入 rules.xlsx」即可，下次掃描會一齊跑。
- **新增全新條件類型**：在 `backend/rules/builtins.py` 寫一個 `Rule` 子類別（宣告 `type / label / requires / params / evaluate(ctx, params)`）再 `register(...)`，規則引擎、掃描器、前端「可用條件類型」表同 Excel 範本會自動出現，無需改掃描流程。
- **API**：`GET /api/rules`、`POST /api/rules/reload`、`GET /api/rules/template`、`POST /api/rules/upload`；`GET /api/signals` 新增 `strategy_id` 參數。

### 預設掃描邏輯（新安裝預設值）

- 市值範圍：0 – 3 億 HKD；日線歷史：3 年
- 盤整窗口：20 日；區間振幅上限：15%；向上突破緩衝：1%；成交量倍數：>= 2.0x（相對過去 20 日平均）；冷卻期：5 日

## 7) 預熱／更新日線快取（建議先做）

```powershell
cd "C:\Users\Admin\Desktop\OpenCode Work\hk-lowcap-breakout\backend"

# 依 settings 的市值範圍，更新全部候選快取（多線程）
python prewarm.py --workers 4

# 只做頭 50 隻、強制重新下載、覆寫市值上限 3 億
python prewarm.py --limit 50 --workers 4 --force --max-cap-yi 3

# 指定代碼（可配 --source-order eastmoney,tencent_sina 測試東方財富主來源）
python prewarm.py --codes 00021,00022,00700 --source-order tencent_sina
```

- 已完成／已最新嘅股票會跳過（除非 `--force`）；失敗會寫入 `data/prewarm_failed.csv` 並可重跑續傳
- 並行下載實測 4 workers 約 0.6 秒／隻；建議 3–5 workers，太高可能被騰訊／新浪限流
- 預熱完成會更新 `data/cache_stats.json`；Dashboard 健康列會即時反映快取數目／最新日期

## 8) 設定欄位（新）

| 欄位 | 說明 |
|---|---|
| `data_source_order` | `tencent_sina`（預設）／`eastmoney,tencent_sina`／`eastmoney` |
| `em_breaker` | 東方財富連續失敗幾隻即停用主來源（預設 2） |
| `fetch_amount` | 備援是否額外抓新浪成交額（預設 False，較慢） |
| `quote_batch_size` / `quote_batch_pause_sec` | 騰訊行情每批隻數（預設 60）／批次間隔（0.15 秒） |
| `kline_batch_pause_sec` | 每隻成功下載後休息（預設 0.25 秒；讀快取不需等） |
| `history_years` | 日線歷史年數（預設 3；只影響新下載，已快取不受影響） |
| 掃描條件 | 市值／股價／成交額／盤整突破／量能／冷卻期已改由 `data/rules.xlsx` 管理；Dashboard「設定」頁只保留數據源、效能及自動排程（舊 `settings` 欄位仍保留作向後兼容／首次遷移來源） |

舊 DB 設定入面嘅 `futu_host`、`futu_port`、`snapshot_*` 會自動忽略；前端已移除 OpenD Host/Port 及「歷史 K 線額度」顯示。

## 9) 檔案結構

```
hk-lowcap-breakout/
├── backend/
│   ├── app.py              # FastAPI：/api/health、/api/settings、/api/scan、/api/kline/{code}...
│   ├── free_data.py        # ★ 免費數據層（HKEX 名單、騰訊快照、日線主／備援、cache 讀寫）
│   ├── scanner.py          # 掃描流程：名單/快照 → 市值篩選 → 快取/下載 → 訊號
│   ├── prewarm.py          # ★ 命令行預熱日線快取（多線程）
│   ├── config.py           # Settings（免費來源設定；HKLC_DATA_DIR 可指向其他 data 目錄）
│   ├── db.py               # SQLite（settings、scan_runs、scan_candidates、signals、stock_cache）
│   ├── signals.py          # 橫行盤整 + 放量向上突破（被 rules/builtins.py 的 breakout 規則呼叫）
│   ├── rules/              # ★ 可擴展規則引擎
│   │   ├── base.py         #   Rule / ParamDef / 參數解析（%、億、萬） / StockContext
│   │   ├── builtins.py     #   內置條件：market_cap / price_range / turnover_min / breakout / momentum / volume_spike
│   │   ├── engine.py       #   組內 AND、組間 OR/AND、snapshot 預篩
│   │   ├── config_io.py    #   Excel 範本產生、解析、逐行驗證
│   │   └── service.py      #   DB ↔ Excel 自動匯入／重載／上傳
│   ├── scan_now.py         # CLI 掃描
│   ├── daily_job.py        # ★ 每日 job（GitHub Actions）：prewarm → 掃描 → 去重 → Telegram → 靜態匯出
│   ├── notify.py           # ★ 通知層（Telegram Bot API、分段、retry；可擴充渠道）
│   ├── signal_format.py    # ★ 訊號格式化（Telegram／靜態 Dashboard 共用；兼容舊摘要）
│   ├── export_static.py    # ★ 匯出唯讀靜態 Dashboard 到 docs/
│   ├── test_core.py        # 單元測試（python -m unittest test_core -v）
│   ├── test_rules.py       # 規則引擎／Excel／DB 遷移單元測試
│   ├── test_github_deploy.py # GitHub 部署層單元測試（格式化／Telegram／state 去重／靜態匯出）
│   └── legacy/             # 舊 futu_client.py（已停用，只作備份；新程式不再 import）
├── frontend/index.html     # Dashboard（免費數據源／快取／規則分頁／策略篩選／深色模式／畫中畫 K 線圖；支援唯讀靜態模式）
├── rules_guide.html        # ★ 規則使用指南（Dashboard「規則」分頁「使用教學」或 /guide）
├── docs/                   # ★ 靜態 Dashboard 輸出（GitHub Pages／Cloudflare Pages 用；由 daily_job 自動更新）
├── data/
│   ├── app.db              # SQLite（settings、scan_runs、signals[多策略]、strategies、strategy_rules、rules_meta…）
│   ├── rules.xlsx          # ★ 掃描規則（策略／條件／說明工作表；可隨時加減條件）
│   ├── state.json          # ★ 每日通知去重狀態（last_notified_trade_date、已推訊號 key）
│   ├── signals_history.json / runs_history.json  # ★ 累積訊號／掃描紀錄（Actions 每次由 repo 還原歷史）
│   ├── cache/              # HK_xxxxx_3y.csv 日線快取（新免費格式 + 可讀舊 Futu 格式）
│   ├── reference/ListOfSecurities.xlsx
│   ├── universe_hkex_main_board.csv
│   └── cache_stats.json
├── .github/workflows/daily.yml # ★ GitHub Actions：cron 09:20 UTC（17:20 HKT）週一至五 + workflow_dispatch
├── DEPLOY_GITHUB.md        # ★ GitHub 部署指南（Secrets、Pages／Cloudflare Pages、檢查清單）
├── start.bat / stop.bat / scan_cli.bat / install_and_run.ps1
└── README.md
```

## 10) 驗證

```powershell
cd backend
python -m unittest discover -p "test_*.py" -v   # 49 個單元測試（原 30 + GitHub 部署層 19）
python scan_now.py 5                         # 只掃頭 5 隻候選（測試用；正常掃全部約 720 隻）
# GitHub 部署層預覽（唔發 Telegram、唔改 state）：
python daily_job.py --dry-run --skip-prewarm --skip-scan --no-lock
```

規則引擎已通過：預設策略對照舊 `analyze_breakout` 在 733 個快取檔命中集合完全一致（10 隻）；離線掃描整合測試（預設 + 複製策略同跑 → 20 個訊號；純快照策略 → 唔讀 K 線出 20 個訊號）；Excel 上傳有效／無效（保留舊規則）、重新載入、範本下載；Playwright 真實瀏覽器驗證「規則」分頁、策略篩選、上傳／還原及下載範本全部 PASS。舊 DB 遷移後 18 筆 signals 保留並標記 `strategy_id='breakout'`。

之前已通過：`/api/health`、`/api/settings`、`/api/kline/HK.00021`、`POST /api/scan`（快取路徑）、`prewarm.py --workers 4` 並行下載（720/720、0 失敗、123 秒）、qfq 因子對照、真實全量掃描。

## 11) 注意事項與限制

- 免費來源只宜個人研究／內部測試；商用、公開發佈或再分發前，請自行確認 HKEX／騰訊／新浪／東方財富條款。
- 騰訊／新浪／東方財富可能隨時限流或改 API；失敗會寫入 `scan_run_errors` 或 `prewarm_failed.csv`，可重跑續傳。HKEX 名單有本機快取，短暫離線仍可用。
- 前復權方法差異：東方財富 qfq 與新浪 qfq 因子算法不同，歷史價可差約 1–2%（例：00700 2023-12-19 收盤東財 298.60 vs 新浪因子 302.93）；cached `source` 欄可辨別，長線回報比較時請留意。
- 停牌股票日線會停在最後交易日，掃描標記 `stale` 不出訊號；回復交易後下次更新會自動補回。
- 本工具只作篩選提示，不構成投資建議。

## 12) GitHub 部署（每日收市後自動掃描 + Telegram + 靜態 Dashboard）

完整步驟見 **[`DEPLOY_GITHUB.md`](DEPLOY_GITHUB.md)**。重點：

- `.github/workflows/daily.yml`：週一至五 `20 9 * * 1-5` UTC（≈ 17:20 HKT）＋ `workflow_dispatch` 手動補跑
  （可選 `force_notify` / `dry_run` / `skip_prewarm`）。
- `backend/daily_job.py`：prewarm → `run_scan()` → 交易日去重（`data/state.json`）→ Telegram
  （每個交易日都 send，即使 0 個新訊號；假期／重跑同一日唔重發）→ 匯出 `docs/`。
- `backend/notify.py`：Telegram Bot API（純文字、自動分段、429/5xx retry）；抽象成 notifier 類，日後可加其他渠道。
- `backend/signal_format.py`：統一訊號精簡結構（策略、市值、收市、成交量穩定／平均換手率或突破／量比／振幅），
  Telegram 與靜態 Dashboard 共用；兼容舊版 summary 文字。
- `backend/export_static.py`：產生唯讀靜態網站 `docs/`（`index.html`、`guide.html`、`data/*.json`、`data/kline/*.json`，
  日線匯出全部可用歷史、約 3 年 K 線）。前端偵測 `window.__HKLC_STATIC__` 自動切換唯讀模式：保留 dark mode、
  最近 N 個交易日篩選、畫中畫陰陽燭（紅升綠跌、hover 成交量、滾輪縮放、拖曳平移、一鍵顯示全部 3 年）；隱藏手動掃描／設定／規則上傳。
- 公開 repo 用 **GitHub Pages**（branch `main`、folder `/docs`）；私人 repo 用 **Cloudflare Pages**
  （輸出目錄 `docs`）。改規則請喺 GitHub 改 `data/rules.xlsx` 再手動 Run workflow。
- 本機預覽靜態版：`python backend/daily_job.py --dry-run --skip-prewarm --skip-scan`，再
  `cd docs && python -m http.server 8080`。
