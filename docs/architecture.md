# 內部怎麼運作

## 一件工作的路徑

```mermaid
stateDiagram-v2
    [*] --> queued: 收下訊息，寫入資料庫
    [*] --> held: 驗收或統整，等前面的結果
    held --> queued: 前面的工作完成
    held --> cancelled: 前面的工作失敗或取消
    queued --> running: 「已接單」貼成功，而且輪到它
    queued --> failed: 「已接單」貼不出去
    queued --> cancelled: !cancel
    running --> done
    running --> failed
    running --> timeout
    running --> cancelled: !cancel
    running --> interrupted: 執行中重新開機
```

沒有任何一條線從結束狀態回到 `queued`。要再做一次，就是一件新的工作、新的編號。

## 怎麼連到 Slack

用 Socket Mode：電腦主動連出去，不需要公開網址，也不用在路由器開埠。每則事件先寫進資料庫，才回報 Slack 已收到。
斷線後會重新連線。Slack 不替關機的電腦保留事件，所以 `catch_up` 會在連上後讀回空檔期間的訊息，送進同一個檢查流程。

## 同時做幾件事

| 執行緒 | 數量 | 工作 |
|---|---|---|
| 接收 | 1 | 維持 Slack 連線，把事件交給檢查流程 |
| 執行 | 每個 CLI 1 條 | 一次跑一件，所以同一個 CLI 不會同時跑兩件一般工作 |
| 判讀 | 每個 CLI 1 條 | 只處理自然語言判讀，不用排在長工作後面 |
| 發送 | 1 | 依序貼訊息，失敗時稍後再試 |
| 心跳 | 1 | 每 5 秒記錄服務還活著 |
| 寄信 | 0 或 1 | 設了 `mail_assistant` 才有。寄信、等回覆、逾時提醒 |
| 叫醒 | 0 或 1 | 設了 `wake_assistant` 才有。啟動對方的排程任務、等回覆、逾時提醒 |
| 報到 | 0 或 1 | 打開 `alarm` 才有。Slack 連著的時候，每 5 分鐘向寄信小程式報到 |
| 共用檔案 | 0 或 1 | 設了 `share_folder` 才有。資料夾不見或寫不進去時，其他工作照常 |

不同討論串可以同時進行。同一串裡，後面的工作會等前面的結束，這樣追問才看得到前一個答案；同一場 `!council` 的成員例外，會同時作答。

## 資料放在哪裡

一個 SQLite 檔（WAL 模式）。每次改動都在一個 `BEGIN IMMEDIATE` 交易裡完成，所以「收下訊息、開工作、排一則回覆」要嘛全部成立，要嘛全部沒發生。

| 表 | 內容 |
|---|---|
| `events` | 收過的訊息。`(channel, ts)` 不能重複，去重靠它 |
| `jobs` | 工作、狀態、答案。驗收也是一件工作，用 `checks` 指回原工作 |
| `history` | 每次狀態變化的時間 |
| `outbox` | 要貼到 Slack 的訊息。貼出去前先記錄；不確定有沒有貼成功時，先回 Slack 查 |
| `memories`、`proposals`、`job_memory` | 記憶、待確認的提議、哪件工作用過哪則記憶 |
| `handoffs` | 交接編號、收件者、期限、回執 |
| `desk_cases` | 一個來源訊息對應一個案件，保留實際送件人、原秘書、專案、階段與期限 |
| `desk_requests` | 每名受邀者每個階段一筆。儲存通知、郵件編號、意見或回報、記憶版本與來源 |
| `desk_views` | 將查詢回覆綁回原案件，送出前再核對是否仍可分享 |
| `mail` | 寄信叫人與原派工回呼（`kind`: `ask`／`callback`）的編號、在等誰、寄出和回覆的時間。不存訊息內容 |
| `wake` | 叫醒另一位助手的編號、狀態和回答。編號寫成 `WAKE-0001`，`kind` 和 `mail` 一樣分成被問和回來看結果 |
| `shared` | 共用資料夾裡 `shared-memory.txt`、`recent-activity.txt` 和每件工作檔上次寫入時的狀態 |
| `missed`、`settled`、`todo`、`todo_file` | 錯過的派工、已處理的項目、上次看清單的時間、清單檔案上次寫入的時間。清單本身不另外存，每次從其他表算出來 |
| `alarm` | 上次報到的時間和問題 |
| `catchup`、`heartbeat`、`socket_session` | 最後在線時間和連線狀態 |

`job_memory` 是撤回記憶的依據：某則記憶停用後，用過它的答案不再帶進後面的工作，還沒貼出的也會攔下。

## 執行一個 CLI

1. 核對執行檔是存在的 `.exe`，參數裡沒有已知的繞過權限旗標。
2. 每件工作開一個新資料夾，只給必要的環境變數。
3. 用 Windows Job Object 包住整個程序樹，逾時或取消時一起結束。
4. 解析輸出，遮掉看起來像憑證的內容，寫入資料庫，再排進 `outbox`。

## 程式檔案

| 檔案 | 內容 |
|---|---|
| `service.py` | 設定、訊息檢查、資料庫、執行緒、指令列 |
| `service_workers.py`、`process_guard.py` | 啟動 CLI、解析輸出、結束程序樹 |
| `service_intent.py`、`service_council.py` | 自然語言判讀、多助手討論 |
| `service_memory.py` | 記憶、提議、撤回 |
| `service_check.py` | 獨立驗收 |
| `service_catchup.py` | 離線補跑 |
| `service_card.py`、`service_handoff.py` | 交接卡、交接回執 |
| `service_desk.py`、`service_progress.py` | [三位秘書的徵詢、轉派與結案](secretary-desk.md)，同專案查詢和交件摘要 |
| `service_thread.py` | 讀同一個討論串的其他訊息 |
| `service_mail.py`、`mail_setup.py` | 寄信叫不會看 Slack 的助手、停機通知，以及一次性的設定 |
| `service_wake.py`、`wake_setup.py` | 用排程任務[叫醒 Claude Duet](wake-claude.md) 這類助手，以及存權杖 |
| `service_todo.py` | 待辦清單，以及共用資料夾裡的 `todo.txt` |
| `service_share.py` | 把共同記憶、最近工作總覽（`recent-activity.txt`）和工作紀錄寫成檔案 |
| `vault.py`、`slack_session.py` | 保管 token、Slack 連線紀錄 |
