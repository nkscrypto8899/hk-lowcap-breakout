# GitHub 部署指南（全 GitHub 自動化）

本文件說明點樣將「港股低市值監察」放上 GitHub：
**GitHub Actions 每日收市後自動掃描 → Telegram 通知 → 自動更新 `docs/` → 免費靜態 Dashboard**。
唔需要部伺服器、唔需要 Futu OpenD。

---

## 0. 流程一覽

```
GitHub Actions（cron 09:20 UTC / 17:20 HKT，週一至五）
  └─ python backend/daily_job.py
       1. prewarm：以啟用策略嘅市值上限（volume_stable 50 億）更新日線快取
       2. run_scan：HKEX 主板名單 + 騰訊行情 → 規則引擎 → 訊號寫入 DB
       3. 比對 data/state.json 的 last_notified_trade_date：
          同一／較舊交易日唔重發（假期唔會重複）；新交易日（即使 0 訊號）都 send
       4. 經 Telegram Bot API 發每日摘要
       5. 匯出唯讀靜態 Dashboard 到 docs/（data/*.json + kline/*.json）
       6. commit + push：docs/、data/state.json、data/signals_history.json、data/runs_history.json
```

- 掃描規則：`data/rules.xlsx`（策略＋條件工作表），改完直接喺 GitHub 網頁 edit（之後手動 Run workflow）。
- 日線快取：`actions/cache`（repo 上限 10GB，7 日未用自動清）；每次 run 都會 restore 最新一份。
- `data/app.db`、`data/cache/` 唔會 commit（`.gitignore`）；持久狀態用 `data/*.json`。
- 手動補跑：GitHub repo → **Actions → HK Low-Cap Daily Scan → Run workflow**。
  - `force_notify`：同一交易日強制重發 Telegram（包含當日全部訊號）。
  - `dry_run`：照掃描／匯出但唔發送、唔改 `state.json`、唔 commit。
  - `skip_prewarm`：跳過 prewarm（快取已有就快好多）。

---

## 1. 本機準備（只做一次）

```powershell
# 1) 確認規則檔係最新 v3（breakout + volume_stable 50 億上限 + 平均換手率）
copy /Y data\rules_updated.xlsx data\rules.xlsx

# 2) 初始 state（乾淨狀態：尚未通知任何交易日）
python output\_init_state.py        # 只建立 data/state.json（已存在唔會覆蓋）

# 3) 本機單元測試（49 tests）
cd backend
python -m unittest discover -p "test_*.py"
```

> `docs/`、`data/signals_history.json`、`data/runs_history.json` 已用本機 DB 種子初始化
> （104 條訊號、13 次掃描），第一次 push 已經有嘢睇。

---

## 2. 建立 GitHub repo 並 push

`hk-lowcap-breakout` 目前冇自己嘅 `.git`（父資料夾嘅 remote 已失效，**千祈唔好喺父資料夾 push**）。
請喺 `hk-lowcap-breakout` 內另開新 repo：

```powershell
cd "C:\Users\Admin\Desktop\OpenCode Work\hk-lowcap-breakout"
git init -b main
git add .
git status            # 確認冇 data/app.db、data/cache、output/ 等
git commit -m "feat: HK low-cap daily screener with GitHub Actions + static dashboard"
git remote add origin https://github.com/<你的帳號>/hk-lowcap-breakout.git
git push -u origin main
```

- `.gitignore` 已排除：`data/app.db*`、`data/cache/`、`data/reference/`、`universe_hkex_main_board.csv`、
  `cache_stats.json`、`prewarm_failed.csv`、`rules_updated.xlsx`、`rules_new_tmp.xlsx`、`output/`、`.env`、`*.tmp`。
- 私有／公開都可以：
  - **公開 repo**：Actions 免費不限分鐘、可用 GitHub Pages（免費）。
  - **私人 repo**：Actions 每月送 2,000 分鐘（Free 方案），每日一個 job 約 5–15 分鐘，夠用；
    但 GitHub Pages 需 Pro，**建議改用 Cloudflare Pages（免費）**，見第 5 節。

---

## 3. 設定 Telegram Bot

1. Telegram 搵 **@BotFather** → `/newbot` → 拎到 **bot token**（格式 `123456789:AA...`）。
2. 將 bot 加入你要收訊息嘅 group／channel，或者直接同 bot 講一句嘢（私人對話）。
3. 拎 **chat id**：
   - 最簡單：將 bot 加去 group，然後用瀏覽器開
     `https://api.telegram.org/bot<TOKEN>/getUpdates`，睇 `"chat":{"id":-100123...}`。
   - 私人對話：`chat.id` 係正數；group／channel 係負數（`-100...`）。
   - 多個收件人可以用逗號分隔。
4. GitHub repo → **Settings → Secrets and variables → Actions → New repository secret**：
   - `TELEGRAM_BOT_TOKEN` = bot token
   - `TELEGRAM_CHAT_ID` = chat id（例：`123456789` 或 `-1001234567890`）
5. （可選）**Variables** → `HKLC_DASHBOARD_URL` = 你的 Dashboard 公開網址（會放入 Telegram 訊息）。
   未設定嘅話 workflow 會自動用 `https://<owner>.github.io/<repo>/`。

### 本機測試 Telegram（可選）

```powershell
$env:TELEGRAM_BOT_TOKEN = "123456:ABC..."
$env:TELEGRAM_CHAT_ID   = "987654321"
python backend\daily_job.py --test-send
```

---

## 4. 啟用 GitHub Actions

- Push 之後去 **Actions** 分頁，確認 workflow「**HK Low-Cap Daily Scan**」出現。
- 第一次建議手動 **Run workflow**：
  - 想先演練：勾 `dry_run`（唔發 Telegram、唔 commit）。
  - 想正式試：直接 Run（`docs/`、`data/state.json`、`data/signals_history.json`、`data/runs_history.json` 會由 bot commit）。
- 之後每個週一至五 **09:20 UTC（17:20 HKT）** 自動跑。
  - GitHub 免費 cron 有機會延遲幾分鐘至幾十分鐘（繁忙時段），但一定係收市後。
  - 需要即時補跑：Actions → Run workflow（`skip_prewarm` 可省掉重複 prewarm 時間）。
- `docs/` 已被 `.gitignore` 排除？**冇**——`docs/` 係要 commit 嘅輸出。

> 小提醒：公開 repo 若連續 60 日冇任何 commit／activity，GitHub 會停用 schedule；
> 呢個 job 每日都會 commit `docs/` 同 `state.json`，所以唔會發生。
> 私人 repo 嘅 cron 就冇 60 日限制。

---

## 5. 公開 Dashboard（唯讀靜態版）

`docs/` 係完整靜態網站：`index.html`、`guide.html`、`data/*.json`、`data/kline/*.json`。
前端會自動偵測 `window.__HKLC_STATIC__`，改成唯讀模式：
- 隱藏「手動掃描」「設定」分頁、「重新載入規則／下載範本／上傳規則」；
- 保留 dark mode、最近 N 個交易日篩選（以最後交易日為基準）、畫中畫陰陽燭（紅升綠跌、hover 成交量、滾輪縮放、拖曳平移）；
- 規則分頁、掃描紀錄、股價圖分頁、規則教學（`guide.html`）全部照用。

### 選項 A：公開 repo → GitHub Pages（免費，最簡單）

1. Repo → **Settings → Pages** →
   - Source：**Deploy from a branch**
   - Branch：**`main`**、folder：**`/docs`** → Save。
2. 等 1–2 分鐘，網址：`https://<owner>.github.io/<repo>/`
3. 去 **Settings → Secrets and variables → Actions → Variables**，
   設定 `HKLC_DASHBOARD_URL` = 上面網址（Telegram 訊息會附連結）。

### 選項 B：私人 repo → Cloudflare Pages（免費）

1. [Cloudflare Dashboard](https://dash.cloudflare.com/) → **Workers & Pages → Create → Pages → Connect to Git**。
2. 授權 GitHub、揀你嘅私人 repo。
3. Build settings：
   - Framework preset：`None`
   - Build command：留空
   - Build output directory：`docs`
4. Save and Deploy → 得到 `https://<project>.pages.dev/`。
5. 將呢個網址填入 GitHub repo 的 Variables `HKLC_DASHBOARD_URL`。
6. 之後每次 Actions push `docs/`，Cloudflare Pages 會自動重新部署（免費）。

> Cloudflare Pages 免費版：500 builds／月、無限靜態請求、100MB 單檔上限、20,000 檔上限。
> `docs/` 目前約 4–10MB、~110 個檔，綽綽有餘。

### 本機預覽靜態版

```powershell
cd docs
python -m http.server 8080
# 開 http://127.0.0.1:8080/
```

---

## 6. 日常操作（GitHub-only）

| 想做的事 | 做法 |
|---|---|
| 改規則（策略／條件） | GitHub 開 `data/rules.xlsx` → 下載 → Excel 改 → 重新上載 commit（或用 `rules_new` 流程）；跟住 Actions → Run workflow |
| 改完規則即刻重跑 | Actions → HK Low-Cap Daily Scan → Run workflow（預設 `force_notify=false`） |
| 強制重發今日 Telegram | Run workflow → `force_notify = true` |
| 演練（唔發送） | Run workflow → `dry_run = true` |
| 睇有冇異常 | Dashboard「掃描紀錄」／「載入最近錯誤」；Telegram 失敗會有異常通知 |
| 改 Dashboard 樣式／內容 | 改 `frontend/index.html` → 下次 run 自動重新匯出（或本機 `python backend/daily_job.py --dry-run --skip-prewarm --skip-scan` 即時預覽） |
| 本機完整跑一次（有 DB） | `python backend\daily_job.py --dry-run --skip-prewarm`（用現有 DB／快取，唔發 Telegram） |

### `data/state.json` 說明

```json
{
  "version": 1,
  "last_notified_trade_date": "2026-12-24",
  "last_notified_run_id": 17,
  "last_notified_at": "2026-12-24T09:35:12+00:00",
  "notified_signal_keys": ["volume_stable|HK.01851|2026-12-24", "..."],
  "last_scan_date": "2026-12-24",
  "last_scan_status": "partial",
  "last_scan_message": "..."
}
```

- `last_notified_trade_date`：最後成功發送 Telegram 嘅交易日 → 假期／重跑同一日唔會重複 send。
- `notified_signal_keys`：已推送訊號 key（`策略|代號|訊號日`），保留 120 日；`force_notify` 會無視。
- 如果 Telegram 發送失敗：`last_notified_trade_date` **唔會更新**，workflow 會 fail（紅色），下次手動重跑會補發。

---

## 7. 重要限制與注意事項

- **GitHub Actions 分鐘數**：公開 repo 免費不限；私人 repo 計入每月 2,000 分鐘（Free）。
  每日 job 實測：prewarm 全量約 5–8 分鐘（有 cache 時只下載新交易日），掃描約 1–2 分鐘；`timeout-minutes: 90`。
- **快取**：`actions/cache` 每 repo 10GB；7 日未被 restore 會清除（我哋每個交易日都用）。
- **Schedule 延遲**：cron 只係「盡量準時」，繁忙時可能遲 10–30 分鐘；唔會影響收市後資料。
- **香港假期**：HKEX 休市日騰訊日線冇新 bar → `latest_completed_trade_date` 仍然係上一個交易日 →
  去重邏輯會 skip 發送（唔會誤報假日訊號）。Dashboard `meta.json` 亦唔會顯示假交易日。
- **數據來源**：`tencent_sina`（騰訊日線 × 新浪 qfq 因子）為預設，免費、免 Futu 額度；
  runner 位於海外，實測全部 PASS（HKEX 名單、騰訊快照、騰訊日線、新浪 qfq）。
- **Telegram 訊息長度**：超過 3,800 字元自動分段；HTML 唔用（純文字，免 escape 問題）。
- **`data/app.db` 唔會 commit**：Actions 每次由 `signals_history.json`／`runs_history.json` 還原歷史
  （冷卻期、Dashboard 歷史訊號、掃描紀錄）。本機 DB 只作本機用。
- **`.github/workflows/daily.yml` 權限**：已設 `permissions: contents: write`；如 repo 設定咗
  「Read and write permissions」限制，Actions 仍可用 workflow 內權限 push（如失敗，去
  Settings → Actions → General → Workflow permissions 選 Read and write permissions）。
- **舊 `nkscrypto8899/hklc-conn-test` 臨時 repo**：`gh` token 缺 `delete_repo` scope 刪唔到，
  請去 GitHub 網頁手動刪除（Settings → Danger Zone → Delete this repository）。

---

## 8. 部署檢查清單

- [ ] `data/rules.xlsx` 已係 v3（2 個策略：低市值橫行突破 + 成交量穩定）
- [ ] 已喺 `hk-lowcap-breakout` 內 `git init` 並 push 到新 GitHub repo（唔係父資料夾）
- [ ] GitHub Secrets：`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`
- [ ] GitHub Variables：`HKLC_DASHBOARD_URL`
- [ ] Actions → Run workflow 手動試一次（可先用 `dry_run`）
- [ ] 收到 Telegram 每日摘要（包含 0 訊號都收到）
- [ ] GitHub Pages（公開 repo）或 Cloudflare Pages（私人 repo）已連到 `docs/`
- [ ] 開 Dashboard 確認唯讀橫幅、訊號表、畫中畫陰陽燭正常
- [ ] （可選）刪除臨時 repo `hklc-conn-test`
