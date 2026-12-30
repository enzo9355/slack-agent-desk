# 真實環境端到端驗收清單（E2E Checklist）

本機自動測試與 `demo.py` 已完整涵蓋六位助手（Dots、Muse、Claude Duet + Claude Code、Codex、Antigravity）的離線閉環。這份清單用於在**真實 Slack、Google Drive 電腦版與 Gmail 小程式**環境下完成最後一次實測，並整理作品集佐證截圖。

> **安全提醒：** `service.json` 已被 `.gitignore` 忽略，絕不可提交到 GitHub；Slack token 與寄信鑰匙只透過 `install.ps1` / `mail_setup.py` 存入 Windows 認證管理員，絕不可貼進對話或截圖。

## 1. 準備 `service.json` 範本

先照 [README.md](../README.md) 完成安裝與離線檢查（`install.ps1 -CheckOnly`），再依實際 ID 啟用以下選用功能：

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
    "slack_site": "https://YOUR-WORKSPACE.slack.com"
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

## 2. 七項實測驗收項目

| # | 驗收項目 | 操作方式 | 預期結果（通過標準） | 實測紀錄 |
|---|---|---|---|---|
| 1 | 服務與寄信健康檢查 | 執行 `service.py status`、`service.py check-slack`、`mail_setup.py check` | 顯示 `running`、`connected`，寄信小程式回傳今日剩餘額度且未寄出測試信 | ☐ |
| 2 | 共同記憶寫入與共用資料夾同步 | 在頻道輸入 `!remember [PROJ-04] 共同 測試用公制單位` | Slack 回覆 `🧠 已記住 M0001`；本機 `share_folder/shared-memory.txt` 與 Google Drive 雲端同步出現 `M0001` | ☐ |
| 3 | Muse 派工 `!council` ＋回呼信閉環 | 以 Muse 發出 `[Muse] !council [PROJ-04] claude codex antigravity 評估一個簡單架構題` | 三位本機 CLI 各自獨立回覆並引用 `M0001` → 主席統整 → Slack 出現 `📬 MAIL-xxxx`（含任務編號）→ Muse 收信後回到原串以 `[Muse] MAIL-xxxx｜...` 回報結論，且未觸發新任務 | ☐ |
| 4 | `recent-activity.txt` 進行中與總覽追蹤 | 在第 3 項執行中與完成後，各開一次 `share_folder/recent-activity.txt` | 執行中於 `【目前進行中】` 看到排隊／執行中的 `JOB-xxxx` 與 `MAIL-xxxx`；結案後清空進行中並於 `【最近工作紀錄】` 看到摘要與 `jobs/` 路徑 | ☐ |
| 5 | Dots 多助手派工單次回呼 | 以 Dots 發出 `[Dots] 請 Codex 和 Antigravity 各自用一句話總結這則訊息` | 第一位完成時**不會**出現回呼；兩位都完成後，才出現**唯一一次** `↩️ 請原派工助手 <@U0DOTS>（Dots）讀取本串成果並向擁有者回報。` | ☐ |
| 6 | Duet 獨立驗收與記憶提議確認 | 以 Duet 發出 `[Duet] !task codex 寫 add 函式。驗收：1. 有 add 函式 2. 附一個測試` | 驗收者完成後顯示 🟢／🔴／🟡 結論與 `**Duet**` 回呼提示（不 self-ping 擁有者）；若有 `[記憶提議]`，確認用 `!remember P0001 共同` 可升格進 `shared-memory.txt` | ☐ |
| 7 | 記憶撤回（fail-closed） | 在第 3 項原串輸入 `!forget [PROJ-04] M0001` | `shared-memory.txt` 不再含 `M0001`，`recent-activity.txt` 與對應 `jobs/YYYY-MM/JOB-xxxx.txt` 的舊成果內容自動收回 | ☐ |

## 3. 作品集截圖建議（務必去敏）

- 截圖前遮掉或確認畫面不含真實 workspace ID、頻道 ID、Email 與任何憑證。
- 建議收錄 2 張實測截圖（放進 `docs/images/` 並在 `README.md` 引用）：
  1. Slack 討論串截圖：完整呈現「秘書派工 → 本機三強回覆 → 主席統整 → `📬 MAIL-xxxx` → 原派工秘書回報結論」。
  2. Google Drive 共用資料夾截圖：顯示 `shared-memory.txt`、`recent-activity.txt` 與 `jobs/` 目錄結構。
- 完成實測後，即可將 `README.md`「已知限制」中「尚未接上真的 Slack、雲端硬碟和信箱」更新為實際測試日期與通過項目。
