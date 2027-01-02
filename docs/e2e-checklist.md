# 真實環境端到端驗收清單（E2E Checklist）

`python demo.py` 用模擬訊息展示流程。`python -m unittest tests.test_e2e_flow` 分別驗證 Dots、Muse、Duet 的派工。下表用來記錄真實環境的結果，請分開記錄「已發出提示」與「原秘書已回報」。

> **安全提醒：** `service.json` 已被 `.gitignore` 忽略，絕不可提交到 GitHub；Slack token 與寄信鑰匙只透過 `install.ps1` / `mail_setup.py` 存入 Windows 認證管理員，絕不可貼進對話或截圖。

## 1. 準備 `service.json` 範本

先將 [service.example.json](../service.example.json) 複製成 `service.json`，保留並填妥 `profiles` 裡三個 CLI 的啟動路徑。以下只列要合併的欄位。請換成自己工作區的 ID、小寫網址、已存在的私人資料夾及核准的收件地址，並只啟用本人授權的助手。再按 [安裝說明](../README.md#自己裝) 執行 `install.ps1 -CheckOnly`。離線檢查通過後仍需完成正式安裝及寄信設定，才可進行下表的連線測試。

```json
{
  "team": "T0YOURTEAM",
  "app": "A0YOURAPP",
  "owner": "U0YOUROWNER",
  "bot_user": "U0YOURBOT",
  "channels": ["C0YOURCHANNEL"],
  "default_worker": "auto",
  "ack_on_accept": true,
  "natural_language": true,
  "acceptance_check": true,
  "catch_up": true,
  "handoff_card": true,
  "thread_context": true,
  "callback_origin": true,
  "share_folder": "G:\\My Drive\\slack-agent-desk-shared",
  "mail_assistant": {
    "delegate": "Muse",
    "address": "YOUR_MUSE_INBOX@example.com",
    "slack_site": "https://your-workspace.slack.com"
  },
  "delegates": [
    {
      "name": "Dots",
      "user": "U0DOTS",
      "app": "A0DOTS",
      "enabled": true,
      "commands": ["task", "council"],
      "per_hour": 6,
      "memory_scope": "dots",
      "memory_proposals": true
    },
    {
      "name": "Muse",
      "user": "U0YOUROWNER",
      "app": "A0MUSE",
      "enabled": true,
      "commands": ["task", "council"],
      "per_hour": 6,
      "direct_requests": true,
      "memory_scope": "muse",
      "memory_proposals": true,
      "footer": "Muse"
    },
    {
      "name": "Duet",
      "user": "U0YOUROWNER",
      "app": "A0DUET",
      "enabled": true,
      "commands": ["task", "council"],
      "per_hour": 6,
      "tag_required": true,
      "aliases": ["Claude Duet"]
    }
  ]
}
```

## 2. 十項實測驗收項目

僅用合成資料。下表的編號是範例，請以這次新增的實際編號為準，特別是第 7 項，只撤回第 2 項新增的測試記憶。第 5、6 項要另外記下原秘書的獨立回覆和原串連結。若只有提示，或由其他人代轉，請註明原因，保留「本人回報」為未驗證。共用資料夾另從雲端下載原檔比對。

| # | 驗收項目 | 操作方式 | 預期結果（通過標準） | 實測紀錄 |
|---|---|---|---|---|
| 1 | 服務與寄信健康檢查 | 執行 `service.py status`、`service.py check-slack`、`mail_setup.py check` | 顯示 `running`、`connected`，寄信小程式回傳今日剩餘額度且未寄出測試信 | ☐ |
| 2 | 共同記憶寫入與共用資料夾同步 | 在頻道輸入 `!remember [PROJ-04] 共同 測試用公制單位` | Slack 回覆 `🧠 已記住 M0001`；本機 `share_folder/shared-memory.txt` 與 Google Drive 雲端同步出現 `M0001` | ☐ |
| 3 | Muse 派工 `!council` ＋回呼信閉環 | 以 Muse 發出 `[Muse] !council [PROJ-04] claude codex antigravity 評估一個簡單架構題` | 三位本機 CLI 各自獨立回覆並引用 `M0001` → 主席統整 → Slack 出現 `📬 MAIL-xxxx`（含任務編號）→ Muse 收信後回到原串以 `[Muse] MAIL-xxxx｜...` 回報結論，且未觸發新任務 | ☐ |
| 4 | `recent-activity.txt` 進行中與總覽追蹤 | 在第 3 項執行中與完成後，各開一次 `share_folder/recent-activity.txt` | 執行中於 `【目前進行中】` 看到排隊／執行中的 `JOB-xxxx` 與 `MAIL-xxxx`；結案後清空進行中並於 `【最近工作紀錄】` 看到摘要與 `jobs/` 路徑 | ☐ |
| 5 | Dots 多助手派工單次回呼 | 以 Dots 發出 `[Dots] 請 Codex 和 Antigravity 各自用一句話總結這則訊息` | 第一位完成時**不會**出現回呼；兩位都完成後，才出現**唯一一次** `↩️ 請原派工助手 <@U0DOTS>（Dots）讀取本串成果並向擁有者回報。` | ☐ |
| 6 | Duet 獨立驗收與記憶提議確認 | 以 Duet 發出 `[Duet] !task codex 寫 add 函式。驗收：1. 有 add 函式 2. 附一個測試` | 驗收者完成後顯示 🟢／🔴／🟡 結論。設了 `wake_assistant` 會出現 `📣 WAKE-xxxx` 叫它回來看；沒設的話，最後一則結果點名 `**Duet**`（不 self-ping 擁有者）；若有 `[記憶提議]`，確認用 `!remember P0001 共同` 可升格進 `shared-memory.txt` | ☐ |
| 7 | 記憶撤回（fail-closed） | 在第 3 項原串輸入 `!forget [PROJ-04] M0001` | `shared-memory.txt` 不再含 `M0001`，`recent-activity.txt` 與對應 `jobs/YYYY-MM/JOB-xxxx.txt` 的舊成果內容自動收回 | ☐ |
| 8 | 叫醒 Duet | 照[叫醒 Claude Duet](wake-claude.md) 設好後，在頻道說「叫 Duet 用一句話總結這串」 | 先出現 `📣 WAKE-xxxx`，幾分鐘內同一串有 Duet 自己發的 `[Duet] WAKE-xxxx｜…`，沒有新任務 | ☐ |
| 9 | 待辦 | 先停掉服務，派一件工作，31 分鐘後再啟動（`catch_up` 和 `todo` 都要開）。接著打「待辦」，再回「重跑 W0001」 | 清單列出錯過的派工；重跑後結果回到原本的討論串；共用資料夾的 `todo.txt` 跟著更新 | ☐ |
| 10 | 停機通知 | 執行 `mail_setup.py alarm` 並打開 `alarm`，再停掉服務 20 分鐘後啟動 | 收到一封警報、一封恢復，各一次 | ☐ |

完成實測後，即可將 `README.md`「已知限制」中「還沒有接上真的 Slack、信箱和 Claude 任務」更新為實際測試日期與通過項目。
