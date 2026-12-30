# 常見問題

## Claude Code 的登入常常失效

同一台電腦也在用 Claude 桌面版或其他 Claude Code 時，它們共用一份登入，可能互相影響。可以讓 Agent Desk 用自己的登入資料夾：

1. 在 PowerShell 登入一次：

   ```powershell
   $env:CLAUDE_CONFIG_DIR="$HOME\.claude-dispatch"; claude auth login
   ```

2. 在 `service.json` 的 `profiles.claude` 加上 `"config_dir": "C:\\Users\\YOU\\.claude-dispatch"`。
3. 重新啟動服務。

## 安裝時說「running scripts is disabled」

Windows 預設不讓人執行 `.ps1`。照 README 的指令，前面加上 `powershell -ExecutionPolicy RemoteSigned -File`，只影響那一次執行。
還是不行，通常是公司或學校的電腦有統一管理，請問管理員，不要自己改電腦的設定。

## 裝好了，打 `!help` 沒有反應

依序檢查：

1. `.\.venv\Scripts\python.exe service.py status` 是不是 `running` 和 `connected`。
2. Agent Desk 有沒有加進頻道。在頻道打 `/invite @Agent Desk`。
3. `service.json` 的 `channels` 是不是這個頻道，`owner` 是不是你自己的成員 ID。改完要重新啟動。
4. 還是沒有，看下一段的記錄檔。

重新啟動的指令，一次一行：

```powershell
.\.venv\Scripts\python.exe service.py stop
.\.venv\Scripts\python.exe service.py resume
Start-ScheduledTask -TaskPath '\SlackAgentDesk\' -TaskName 'slack-agent-desk'
```

最後一行說找不到排程時，代表安裝時改用了「啟動」資料夾的捷徑。登出再登入 Windows 就會啟動。

## 助手派工沒有反應

看 `%LOCALAPPDATA%\slack-agent-desk\runtime` 裡的記錄檔。`dispatch=` 後面是沒有收下的原因，同一行有訊息的 `app_id`，可以拿來填 `delegates`。記錄不含訊息內容。

## 停掉之後不會自己啟動

這是緊急停止的設計。確認沒問題後執行：

```powershell
.\.venv\Scripts\python.exe service.py resume
```

再登出、重新登入 Windows，或照上面的指令啟動。
