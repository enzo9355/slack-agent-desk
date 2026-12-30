# 從 Agent Dispatch Router 升級

舊版與新版使用不同的資料目錄、排程名稱及 Windows 認證項目。請先保留一份舊版程式與本機設定，兩版不可同時連接同一個 Slack App。

1. 在舊版用 `.\.venv\Scripts\python.exe service.py status` 確認沒有執行中、等待中或送達未明的項目。執行舊版 `powershell -ExecutionPolicy RemoteSigned -File .\uninstall.ps1`（不加 `-RemoveTokens`），等它完全停止，確認舊排程或啟動捷徑已移除。
2. 在本機備份整個 `%LOCALAPPDATA%\agent-dispatch-router`。新版資料夾尚不存在時，把舊資料夾完整複製為 `%LOCALAPPDATA%\slack-agent-desk`，保留原檔。若新版已有資料，先停止，勿合併或覆蓋兩個資料庫。將舊版的 `service.json` 複製到新程式目錄，逐項核對新版範例。
3. 在新版跑 README 的離線檢查，確認 `service.py status` 顯示原來的工作筆數。解除複製過來的停止標記（`.\.venv\Scripts\python.exe service.py resume`）後執行新版安裝。請在新版遮蔽輸入框重新輸入 Slack token，勿將 token 寫進檔案。
4. 確認新版連線數為 1，核對原任務與記憶。若須回退，先用新版解除安裝並等它停止，保留兩份資料，再於舊版執行 `service.py resume` 及舊版安裝。新版本運作期間的紀錄不會自動回寫，請先對帳，避免重新派工。
