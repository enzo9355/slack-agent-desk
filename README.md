# Slack Agent Desk

![派工所的剪紙插圖：桌上有一張寫著「你們覺得呢？」的 Slack 紙條，屋裡三個窗口是 Claude Code、Codex 和 Antigravity，旁邊有放記憶和紀錄的櫃子，還有一封寄給 Muse 的信](docs/images/intro.png)

讓你用的幾個 AI 共用同一份記憶，也能互相派工。

你在 Slack 說一句話，電腦上的本機 CLI（Claude Code、Codex、Antigravity）會各自回答，答案貼回同一串。你自己在雲端用的 AI Agent（以下以 Dots、Muse、Claude Duet 為例，不限這三個名字或工具），也能在同一個頻道派工、討論和看結果，前提是你允許。

[先看示範](#先看示範)｜[能做什麼](#能做什麼)｜[叫 AI 幫你裝](#叫-ai-幫你裝)｜[自己裝](#自己裝)｜[安全設計](#安全設計)｜[已知限制](#已知限制)｜[English summary](#english-summary)

## 這個專案的想法

同時用好幾個 AI 的時候，每一個都只知道自己那邊的事。換一個接手，就要把前面講過的再貼一次，還要自己記住誰做到哪裡。這個專案想做兩件事：

**共同記憶。** 一件事你確認過一次，本機 CLI 開工前都會先讀到，雲端 AI Agent 可以到共用資料夾讀同一份。AI 可以提議要記什麼，存不存由你決定。只跟某一個 AI 有關的，可以只給它。

**共同派工。** 你和你允許的 AI，都在同一個地方派工。誰接了什麼、做到哪裡、答案是什麼，都留在同一串，也可以寫成紀錄給其他 AI 讀。需要不同意見時，讓它們各自回答，最後由一位統整。

![流程圖：你或你允許的 AI 在 Slack 說一句話，你的電腦核對身分和重複、帶上前文和記憶，三個 CLI 各自回答，遮掉像密碼的內容並標出模型，貼回同一串，再由一位統整，你看結論。Muse 或 Claude Duet 派的工作，做完會通知它回來跟你說。共同記憶、工作紀錄和待辦清單可以寫進共用資料夾。電腦 15 分鐘沒有回應，會寄信通知你](docs/images/how-it-works.png)

只讓 AI 在 Slack 互相傳話還不夠，會遇到這些狀況：

- 電腦關機時派的工作，沒有人知道它不見了。
- 同一則訊息送來兩次，就做兩次。
- 助手說「已測試」，但其實沒有。
- 貼了一則「請接手」，就以為對方接了。

所以中間多了一個在你電腦上跑的程式：每件工作有編號、只收允許的人、結果不明就停下來問。

## 先看示範

不用 token、不用登入、不用安裝套件，有 Python 就能跑：

```powershell
python demo.py
```

Slack 訊息和 CLI 的回答是預先寫好的，身分核對、補跑、去重、驗收判定和交接記錄由正式程式執行。節錄：

<!-- demo -->
```text
━━ 2. 重新連線：近的補跑，太舊的只通知，不認識的人不理會
Agent Desk｜⏭️ 這則指令 45 分鐘後才送到 Agent Desk（電腦可能剛開機或斷線），為避免延遲誤觸沒有執行。還要做的話，請擁有者回「重跑 W0001」。
Agent Desk｜收到，JOB-0001 派給 Codex（前面還有 0 件）。完成後由 Claude Code 驗收。

━━ 3. Slack 又把同一則訊息送來一次
任務數：1 → 1，沒有重複執行

━━ 4. Codex 交件，自稱附了測試。驗收的 Claude Code 說通過，但引用的依據在成果裡找不到
…
Agent Desk｜🟡 JOB-0002｜Claude Code｜驗收 JOB-0001：無法判斷｜完成（12 秒）

━━ 10. 打「待辦」，看還有什麼等你決定
…
Agent Desk｜🔁 W0001 已重跑，新編號 JOB-0008，結果會貼回原本的討論串。
```

`python demo.py --desk` 是另一段：先問兩位秘書的意見，再派工，最後由一開始接題的那位回報。

三個 CLI 都是選用的，裝一個就能跑。狀態變化、資料表和同時執行的規則，寫在 [docs/architecture.md](docs/architecture.md)。

## 能做什麼

| 你在頻道打 | 會發生什麼 |
|---|---|
| `!task codex 解釋這段程式…` | 交給 Codex |
| `!task 把這段話濃縮成三點…` | 自動分派：程式相關優先給 Codex，其他優先給 Claude Code |
| `!council 該用 SQLite 還是 Postgres？` | 兩三位助手各自作答、互相看不到，再由一位統整共識和分歧（需要至少兩個 CLI） |
| `請 Codex 檢查這個做法…`、`你們都同意嗎？` | 自然語言派工（`natural_language` 設為 `true` 才有）。直接發問、不點名，只有你本人打字才算 |
| `!remember [PROJ-04] 共同 內容` | 存一則專案記憶，之後的任務會帶上 |
| `!remember 共同 取代 M0001 新內容` | 更正舊記憶。舊的會停用，之後追問時也不再帶入用過它的舊答案 |
| `待辦` | 列出等你決定的事（`todo` 設為 `true` 才有），見[下面](#不漏掉事情) |
| `!status`、`!cancel JOB-0001`、`!help` | 查狀態、取消、看完整用法 |

在同一個討論串追問，助手會看到前面的問答。結果的標題會寫用了哪個模型，例如 `Codex（gpt-6.3-astra）`。缺少必要的材料時，助手會先寫「缺資料：」，不會硬猜。

其他功能預設都是關的，在 `service.json` 打開才有。建議先用基本的，需要哪一項再開。

| 設定 | 開啟後 |
|---|---|
| `thread_context` | 助手看得到同一串裡你和其他 AI 說過的話，不用重貼。在討論串裡只打 `codex claude`，就是叫他們看完這串再回答 |
| `acceptance_check` | 任務裡寫「驗收：1. … 2. …」，完成後由另一位助手逐條檢查。結論有通過、不通過、無法判斷三種，引用的依據對不上成果就不算通過 |
| `catch_up` | 重新連線後，補跑離線時最近 30 分鐘的派工，更早的只通知。緊急停止期間的一律不跑 |
| `todo` | 打「待辦」，列出失敗的工作、錯過的派工和等你確認的記憶 |
| `alarm` | 電腦 15 分鐘沒有回應，就寄信給你 |
| `share_folder` | 把共同記憶、工作紀錄和待辦清單寫成文字檔，給雲端 AI Agent 讀 |
| `mail_assistant` | 寄信叫不會看 Slack 的雲端 AI Agent（例如 Muse） |
| `wake_assistant` | 透過排程任務叫醒雲端 AI Agent（例如 Claude Duet），讓它直接回在討論串 |
| `callback_origin` | 雲端 AI Agent 派的工作全部做完後，通知派工的那位回來看結果、向你回報 |
| `handoff_card` | `!card JOB-0001` 產生交接卡；`!handoff JOB-0001 Scout 30` 交給另一位助手，30 分鐘內沒有回執就顯示逾時 |
| `secretaries` | `!desk [PROJ-04] Scout --discuss 題目` 先收其他秘書的意見再派工，最後由接題的那位回報。有任務喚醒的助手可設為 `wake`，由它在原串直接回覆編號。見[三位秘書如何接力](docs/secretary-desk.md) |

## 讓雲端的 AI 一起做

本機 CLI（Claude Code、Codex、Antigravity）在同一台電腦上，共用同一份記憶和前文。雲端 AI Agent（以下依觸發方式以 Dots、Muse、Claude Duet 為例，實際可換成你自己的任何 Agent）看不到你的電腦，所以要分別處理兩件事：怎麼知道進度，怎麼叫得動。

### 共用資料夾：讓它們知道進度

`share_folder` 填一個已經存在的資料夾，例如 Google Drive 電腦版裡的資料夾，再請你的 AI 去那裡讀：

- `shared-memory.txt`：你用 `!remember` 存給大家的記憶。某位助手專屬的、看起來像聯絡資料的，都不會寫進去。
- `recent-activity.txt`：最近 20 件工作的總覽，含狀態、派工人、摘要和檔案位置。
- `jobs/2026-12/JOB-0001.txt`：每件工作一份，接到時寫題目，做完補上答案。用到專屬記憶的答案只寫「存在擁有者的電腦」。
- `todo.txt`：等你決定的事。要同時打開 `todo` 才有。

這些檔案只寫不讀，改了也不會改到記憶。上傳由雲端硬碟的程式負責，Agent Desk 不知道傳上去了沒有。

### 叫得動：三種雲端 AI Agent，三種方法

| 對方（雲端 AI Agent 類型） | 怎麼叫 | 設定 |
|---|---|---|
| 有自己的 Slack 帳號，被點名就會回（例如 Dots） | 在 Slack 直接 @ 它 | 不用 |
| 看不到 Slack 通知，但會處理你寄的信（例如 Muse） | 說「叫 Muse 看這版」，Agent Desk 替你寄一封信給它 | `mail_assistant` |
| 可以設排程任務（例如 Claude Duet） | 說「叫 Duet 看這版」，Agent Desk 啟動它的任務 | `wake_assistant`，步驟見[叫醒 Claude Duet](docs/wake-claude.md) |

這樣說話要先打開 `natural_language`，不開的話就打 `!task Muse 內容`。
和電腦上的助手一起叫的時候，Duet 會同時作答，統整的人最多等它五分鐘。寄信叫的那位最後才回，由它統整大家的意見。叫不到就改由電腦上的助手統整。

**寄信的設定。** 填好下面這段，`delegate` 是 `delegates` 裡已啟用的一位：

```json
"mail_assistant": {"delegate": "Muse", "address": "你的 AI 的收信地址", "slack_site": "https://你的工作區.slack.com"}
```

再自己開 PowerShell 執行這行，照畫面做，大約五分鐘：

```powershell
.\.venv\Scripts\python.exe mail_setup.py setup
```

寄信的是你自己 Google 帳號裡的一個小程式，只能寄信、不能讀信，內容和收件人都寫死，每天最多 30 封。Agent Desk 手上只有叫它寄這封信的鑰匙，存在 Windows 認證管理員。

### 誰派的，做完就通知誰

打開 `callback_origin` 之後，允許的 AI 自己派出去的工作全部結束（含統整和驗收），Agent Desk 會通知它一次，請它讀完成果、回來向你回報。Muse 用寄信，Duet 用啟動任務，其他助手在最後一則結果裡點名。

這只代表通知送出去了。它有沒有真的回報，要看原串裡有沒有它自己的訊息，開頭會有同一個 `MAIL` 或 `WAKE` 編號。

## 不漏掉事情

**待辦。** 打開 `todo`，在 Slack 打「待辦」，會列出：

- 失敗、逾時或中斷的工作
- 電腦關機時錯過的派工，留 7 天（要同時打開 `catch_up`）
- 沒有結論或卡住的討論，留 7 天
- AI 提議、你還沒決定要不要記的事

照編號回一句就好，例如 `重跑 W0001`、`略過 JOB-0174`、`收下 P0003 共同`、`其他不要`。有新的事，每天最多提醒一次。
同時設了 `share_folder` 的話，清單也會寫成 `todo.txt`，你可以在 Muse 或 Duet 自己的 App 裡請它唸給你聽。要決定還是得由你在 Slack 回，因為 AI 沒辦法證明那是你說的。

**停機通知。** 電腦關機的時候，它自己沒辦法告訴你。打開 `alarm`，Agent Desk 每 5 分鐘向你 Google 帳號裡的寄信小程式報到一次。15 分鐘沒有報到，小程式就寄信給你，恢復時再寄一封。要先設好上面的寄信，再執行：

```powershell
.\.venv\Scripts\python.exe mail_setup.py alarm
```

**討論不會卡住。** 用 `!desk` 徵詢意見，時間到了還有人沒回，就用已經收到的意見做結論，寫明缺了誰。一個意見都沒有，就說沒有結論。

## 叫 AI 幫你裝

把下面這段貼給你電腦上能執行指令的 AI 助手，例如 Claude Code 或 Codex：

```text
請幫我在這台 Windows 電腦安裝 Slack Agent Desk。
1. 只用這個來源：https://github.com/enzo9355/slack-agent-desk
2. 先下載到我的使用者資料夾，不要執行裡面的程式。完整讀過 skills/install-slack-agent-desk/SKILL.md，再照裡面的步驟和規則做。
3. 不要問我 Slack token，也不要替我輸入。需要我動手的地方，停下來等我。
```

AI 負責檢查電腦、下載、填設定和離線檢查，經你同意後會用你的 CLI 各試跑一次。建立 Slack App、輸入 `INSTALL`、貼 token，都由你自己做。
它應該遵守的規則寫在[這份說明](skills/install-slack-agent-desk/SKILL.md)，建議你先看過。如果它向你要 token、要你關掉防毒，或沒問你就往下做，請停下來。

規則是寫給 AI 看的文字，不是技術上的限制，AI 還是可能沒照做。所以 token 只貼在你自己開的 PowerShell 視窗，其他地方都不要貼。

## 自己裝

需要 Windows 10/11、Python 3（測試過 3.10 和 3.14）、一個你能新增 App 的 Slack 工作區，以及至少一個已登入的 CLI。
CLI 要是 `.exe` 安裝版；npm 裝的 `.cmd` 不支援。

1. **建立 Slack App。** 到 <https://api.slack.com/apps> 選 *From a manifest*，貼上 [slack-manifest.json](slack-manifest.json)，安裝到工作區。App 在 Slack 裡的名字是 Agent Desk。
2. **取得兩個 token，先不要貼到任何地方。** *Basic Information → App-Level Tokens* 建一個有 `connections:write` 的 `xapp-` token；*OAuth & Permissions* 有 `xoxb-` token。
3. **把 App 加進頻道。** 在要用的公開頻道打 `/invite @Agent Desk`。
4. **填設定。** 把 [service.example.json](service.example.json) 複製成 `service.json`，填入 Slack ID 和 CLI 路徑，沒裝的 CLI 從 `profiles` 刪掉。`service.json` 已列在 `.gitignore`。
   - `team`、`channels`：網頁版 Slack 網址裡的 `T…` 和 `C…`
   - `owner`、`bot_user`：你和這個 App 的個人檔案裡的「複製成員 ID」
   - `app`：App 的 *Basic Information* 頁
5. **先做離線檢查，再安裝。** 安裝程式會先問你要不要裝，輸入 `INSTALL` 之後才請你貼 token（畫面不會顯示），並設定登入時自動啟動。
   Windows 預設不讓人執行 `.ps1`，所以指令前面多一段 `-ExecutionPolicy`，只影響這一次，不會改電腦的設定。用 ZIP 下載的，解壓縮前先在 ZIP 的「內容」勾選「解除封鎖」。

```powershell
powershell -ExecutionPolicy RemoteSigned -File .\install.ps1 -CheckOnly
```

```powershell
powershell -ExecutionPolicy RemoteSigned -File .\install.ps1
```

不經過 Slack，直接試跑一次真的 CLI：

```powershell
.\.venv\Scripts\python.exe service.py selftest --worker codex
```

緊急停止（重開機後也不會自己啟動，直到你執行 `service.py resume`）：

```powershell
.\.venv\Scripts\python.exe service.py stop
```

移除用 `powershell -ExecutionPolicy RemoteSigned -File .\uninstall.ps1`，加上 `-RemoveTokens` 會一併刪掉存在電腦裡的 token。資料庫、記錄和結果都在 `%LOCALAPPDATA%\slack-agent-desk`，不會自動刪除。

用過舊名 Agent Dispatch Router 的人，請照[升級說明](docs/upgrade.md)做。

## 讓其他 AI 助手派工

在 `service.json` 的 `delegates` 列出每一位，並把 `enabled` 設為 `true`。判斷身分只看 Slack 的「使用者 ID＋App ID」，名字和標籤不算數。
只加你自己的助手。派工用的是你的個人方案，不要開放給同事、朋友或別人的助手。
助手只能開新任務，以及對指名給自己的交接回執。不能取消、查狀態或改記憶。教助手怎麼寫派工訊息的說明在 [skills/dispatch-to-local-agents](skills/dispatch-to-local-agents/SKILL.md)。

| 欄位 | 用途 |
|---|---|
| `user`、`app` | 這位助手發訊息時的 Slack 使用者 ID 和 App ID。訊息被拒時，記錄檔會寫出 App ID |
| `per_hour` | 每小時最多幾件（1–30） |
| `tag_required` | 多個產品共用同一個 Slack App 時**一定要開**，只有以 `[名稱]` 開頭的訊息才算派工 |
| `direct_requests` | 允許不加標籤、直接點名的自然語言派工。只適用以你的帳號發文的 App |
| `natural_only` | 只收自然語言，不收 `!` 指令 |
| `memory_scope`、`memory_proposals` | 讓助手提議記憶。每一則都要你用 `!remember P0001` 確認才會存 |
| `aliases`、`footer` | 助手的其他稱呼；Slack 附在訊息後面的 App 名稱 |

## 安全設計

- **只收允許的人。** 工作區、App、頻道、發訊者都要相符。編輯過的訊息、不在允許名單的機器人、Agent Desk 自己的回覆都不收。
- **去重、不自動重跑。** 用 Slack 的頻道和訊息時間戳去重，重送的訊息不會再開一件。逾時、當機或結果不明時會告訴你，不會自動再跑。
- **先回覆再執行。** Slack 確認收到「已接單」的回覆後才會開始。
- **限量。** 每位助手有每小時上限，每個 CLI 有排隊上限，太舊的訊息不執行。
- **CLI 以不給工具的方式啟動。** Claude Code 的工具清單是空的，Codex 用唯讀沙盒並關掉終端機，Antigravity 的工具呼叫全部拒絕。命令列若出現已知的繞過權限旗標，就不啟動。這靠各家 CLI 自己的旗標，不是作業系統層級的隔離；目前使用的版本是 Claude Code 2.1.356、Codex 0.177.4、Antigravity 1.6.4。
- **最小環境。** 子程序拿不到 Slack token 或 API key，逾時或取消會結束整個程序樹。
- **遮蔽憑證。** 回答裡看起來像 token 或金鑰的內容，貼回 Slack 前會遮掉。這是比對常見格式，不保證抓到全部。
- **Slack token 放在 Windows 認證管理員**，不寫進專案檔案。同一個 Windows 帳號執行的其他程式仍可能讀得到。

每項取捨的理由、沒選的做法和代價，寫在 [docs/decisions.md](docs/decisions.md)。

## 測過哪些出錯的情況

| 情況 | 預期 | 測試 |
|---|---|---|
| 同一則訊息送兩次，或離線補讀時又送一次 | 只有一件任務 | `test_once_per_event_and_message`、`test_same_message_never_runs_twice` |
| 執行到一半重開機 | 標成中斷並通知，不重跑 | `test_recover_never_reruns` |
| 「已接單」貼不出去 | 不執行 | `test_failed_ack_and_cancel_never_run` |
| Slack 沒回應，不知道訊息貼出去沒有 | 先查有沒有貼過，不貼第二次 | `test_ambiguous_send_is_reconciled_not_duplicated` |
| 冒名、其他 App、編輯過的訊息 | 不能啟動新派工。已受邀的 Slack 秘書可編輯完成同一則回報或意見 | `test_only_plain_owner_messages_dispatch`、`test_delayed_edited_bot_only_a_receipt` |
| 秘書少回一份意見 | 時間到了用現有意見結案，寫明缺誰。沒有意見就沒有結論 | `test_late_discussion_ends_with_the_opinions_there_are`、`test_no_opinion_at_all_is_no_conclusion` |
| 有人代替別人回報 | 不算數，案件不會結束 | `test_signatures_order_replay_and_scope` |
| 新串接手或撤回原始記憶 | 同專案可接續，撤回後不再引用相關成果 | `test_cross_thread_scope_revocation_and_fresh` |
| 逾時或取消 | 連同子程序一起結束 | `test_timeout_and_cancel_end_the_whole_tree` |
| 驗收者說通過，但漏項或引用了不存在的文字 | 改判「無法判斷」 | `test_missing_extra_duplicate_and_fake_quotes` |
| 用到個別記憶的成果 | 不交給別家助手，也不能交接 | `test_private_memory_never_reaches_the_checker`、`test_only_public_finished_work_and_known_recipients` |
| 別的 App、別的討論串或逾時後的回執 | 不算接手 | `test_receipts_have_no_dispatch_or_closure_authority`、`test_timeout_persists_across_restart` |
| 緊急停止期間有人派工 | 恢復後也不跑 | `test_after_emergency_stop_nothing_runs` |
| 寄信途中斷線或重開機 | 不會寄第二封 | `test_same_message_twice_and_restart`、`test_script` |
| 寄信或叫醒的 AI 在回覆裡又點名別人 | 只結案，不派新工作 | `test_answer_closes_and_starts_nothing`、`test_an_answer_starts_nothing_whatever_it_says` |
| 啟動 Duet 之後斷線，不知道有沒有成功 | 當作已經叫了，不叫第二次 | `test_what_every_answer_means` |
| 電腦關機時錯過的派工 | 放進待辦，你說要才跑，而且只跑一次 | `test_kept_then_run_once` |
| 別的 AI 冒用「收下」「重跑」 | 不理會，只有你本人打的才算 | `test_exact_words_from_the_owner_only` |
| 電腦停掉又恢復 | 停一次寄一封，恢復再寄一封，不會一直寄 | `test_outage_mail` |
| 撤回一則記憶 | 用過它的答案也從共用資料夾拿掉 | `test_forgotten_memory_takes_the_answer_back` |

測試用假的 Slack 和假的 CLI，不需要 token、連線或登入：

```powershell
.\.venv\Scripts\python.exe -m unittest
```

## 中斷時的處理

- 寫入結果檔失敗時，完整答案仍保留在本機資料庫。私人答案只顯示提示。
- 回覆送達不明時，會逐頁查詢原串。頁面不完整就維持待確認，避免直接重送。
- 補漏優先處理時效內的派工。交接期限依 Slack 回執發送時間判斷，仍受事件時效、緊急停止和手動關閉限制。每次送出交接前都會重新核對來源、期限與狀態。
- 外部助手需要自己的事件觸發器或排程。可先在指定討論串放一組隨機測試碼，讓助手自行讀回，再比對執行紀錄、發送者與原串。若對方只能讀取，請在對方介面驗證，勿把已排程當成已接手。

## 已知限制

- 目前只在一台電腦上跑過。從下載到離線檢查，用全新的一份試過；**還沒有用全新的 Slack App 從頭到尾裝過一次**。裝的時候卡住，歡迎開 issue。
- 選用功能主要靠自動測試。`thread_context`、`share_folder`、`mail_assistant` 另外接上模擬的 Slack、用真的 CLI 走過完整流程。`todo`、`alarm`、`wake_assistant`、`callback_origin`、`secretaries` 在這個公開版只有自動測試和離線示範，還沒有接上真的 Slack、信箱和 Claude 任務。自己要驗證時，可以照[實機驗收清單](docs/e2e-checklist.md)。
- 只支援 Windows，結束程式和 token 存放都用 Windows 功能。
- 派出去的 CLI 沒有工具，不會上網、讀檔或改檔，只根據訊息內容回答，所以材料要寫進訊息。
- 附的 Slack 設定只支援公開頻道。就算頻道裡只有你，同一個工作區的其他成員也能搜尋、查看和加入，所以最好用只有自己的工作區。私人頻道要自己加 `groups:history` 權限和 `message.groups` 事件。
- 指令和結果都會貼在頻道裡。只有用到某位助手專屬記憶的答案不會貼出來，頻道只看到完成通知，全文存在本機。
- 叫不叫得醒雲端的 AI，要看對方的產品。Agent Desk 只能送出請求，不保證對方會處理，也不保證多久。有些 AI 會先要求你本人確認。
- `wake_assistant` 用的是 Claude 排程任務的 API 觸發，Anthropic 改了做法就可能失效。
- 停機通知靠你的 Google 帳號執行小程式。Google 停用它或額度用完時，就不會寄信。
- 自然語言派工遇到不明確的訊息，會多用一次 CLI 判讀。
- CLI 的登入可能會過期。任務會失敗並回報，處理方法見 [docs/troubleshooting.md](docs/troubleshooting.md)。
- 介面文字目前只有繁體中文。

## 使用條款

Agent Desk 使用你自己安裝、登入的官方 CLI，登入資料由各 CLI 管理。Slack 的兩個 token 由安裝程式存入 Windows 認證管理員，服務連線時讀取，不傳給子程序。
沒有任何廠商審核或認可過這個專案。各家對自動化使用的規定不同，也可能改變，使用前請自己確認：
[Anthropic](https://code.claude.com/docs/en/legal-and-compliance)、
[OpenAI Codex](https://learn.chatgpt.com/docs/non-interactive-mode)、
[Google Antigravity](https://antigravity.google/terms)。
每次派工都會用到你自己的方案額度。

2026-12-26 查看時，Claude Code 的說明把 Pro、Max 方案的額度定位為一般的個人使用，也不允許第三方替其他使用者轉送請求；Antigravity 的條款允許用 CLI 的無介面模式，但禁止多人共用個人方案；Codex 的說明建議自動化優先用 API key，沒有提到由誰觸發。三家都沒有直接談到從 Slack 觸發自己電腦的做法。這是作者的閱讀結果，不是法律意見。

## 關於這個專案

作者是 [enzo9355](https://github.com/enzo9355)，負責需求、取捨和驗收。程式碼主要由 Claude Code、Codex 和 Antigravity 撰寫，分工寫在 [CONTRIBUTORS.md](CONTRIBUTORS.md)。

「待辦」的想法來自 [MiceCrew](https://github.com/micecrew/MiceCrew)，只參考想法，沒有使用它的程式碼。

這是個人專案，和 Slack 官方無關，也沒有經過 Slack 審核或支持。

以 [MIT 授權](LICENSE)釋出。你可以使用、修改和散布，請保留版權聲明。

## English summary

The idea: let the AI assistants you use share one memory and one place to hand each other work.

You say something in Slack. The local CLIs on your own Windows computer (Claude Code, Codex, and Antigravity) each answer in the same thread, and cloud AI agents you allow can dispatch, discuss, and read along. A small local service sits in between: it checks who is asking, runs each message once and starts the official CLIs. Any one of the three is enough.

- **Dispatch:** `!task`, `!council` (independent answers, then a synthesis) or plain language. Other AI assistants can dispatch too, if you allow-list their Slack user ID and app ID.
- **Install with an AI assistant:** ask it to clone this repository and follow [`skills/install-slack-agent-desk/SKILL.md`](skills/install-slack-agent-desk/SKILL.md) in full. You create the Slack App, enter the tokens and confirm the install yourself. Never paste a token into a chat.
- **Try it:** `python demo.py` plays a scripted story through the real dispatch rules. No token, sign-in, network or package needed.
- **A desk for secretaries (opt-in):** `!desk` collects the opinions of your other assistants first, hands the work to a local CLI, and lets the assistant that took the question report back. When time runs out it concludes with the opinions it has and names who is missing. Try `python demo.py --desk`; see [the walkthrough](docs/secretary-desk.md).
- **Checks and handoffs (opt-in):** a second assistant checks a result against criteria fixed at dispatch, and the service downgrades a "pass" whose quoted evidence is not in the result. Requests missed while offline are picked up if recent, reported if old. Handoffs stay open until the named assistant sends a numbered receipt.
- **Safety:** allow-listed senders, hourly limits, de-duplication by Slack message, no automatic re-run, a persistent emergency stop, CLIs started with no tools or in a read-only sandbox, a minimal child environment, and redaction of common token formats.
- **Memory:** shared, per-project and per-assistant notes. Assistants can only suggest; the owner approves.
- **Shared context (opt-in):** jobs can read the rest of the Slack thread; approved shared memories, a digest of the latest 20 jobs, one text file per job and the waiting list can be written to a folder in your cloud drive for assistants that cannot see this computer.
- **Reaching cloud AI agents that ignore Slack (opt-in):** a send-only script in your own Google account mails one of them (e.g., Muse); another (e.g., Claude Duet) is woken through its own scheduled task, which you write yourself ([guide, in Chinese](docs/wake-claude.md)). These names are examples of cloud AI agents, not required products. With `callback_origin`, the agent that handed out the work is called once when all of it has ended.
- **Nothing gets lost (opt-in):** the waiting list shows failed jobs, requests missed while the computer was off, unfinished discussions and memory proposals. Only the owner can settle an item, and one item runs again once. If the computer goes silent for 15 minutes, the Google script mails you.
- **How far this is tested:** automated tests cover everything. Thread context, shared files and mail also ran once with real CLIs against a simulated Slack. The newer options have not yet been used with a real Slack, mailbox or Claude task in this public version.
- **Limits:** Windows only, public channels by default, Traditional Chinese interface, and the CLIs intentionally run tool-less (text-in/text-out deliberation and review desk; they cannot browse, read or edit files).
- **Terms:** the service starts the official CLIs you installed and signed in to. It never reads their login tokens. No vendor has reviewed or approved this project, so check each vendor's terms yourself. It is not created by, affiliated with, or supported by Slack Technologies, LLC.
- **Authorship:** most of the code was written and refined by AI assistants (Claude Code, Codex and Antigravity) under the author's direction and review.
- **License:** [MIT](LICENSE), © 2026 enzo9355.
