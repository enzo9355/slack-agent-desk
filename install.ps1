param([switch]$CheckOnly, [string]$Python = '')
# Slack Agent Desk 安裝。請在你自己開的一般 PowerShell 視窗執行（不需要系統管理員）。
# 會做的事：準備 .venv -> 離線檢查 -> 你輸入 INSTALL -> 遮蔽輸入兩個 Slack token 存進 Windows 認證管理員
#          -> 驗證 token -> 註冊「登入時自動啟動」並立刻啟動 -> 確認已連上 Slack。
# 輸入 INSTALL 之前，不會存 token，也不會設定自動啟動。
# -CheckOnly   只做到離線檢查，不碰 token 和排程。
# -Python      指定建立 .venv 用的 python.exe；不指定就用 py -3。
$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
$Py = Join-Path $Root '.venv\Scripts\python.exe'
$PyW = Join-Path $Root '.venv\Scripts\pythonw.exe'
$TaskPath = '\SlackAgentDesk\'
$TaskName = 'slack-agent-desk'
$Lnk = Join-Path ([Environment]::GetFolderPath('Startup')) "$TaskName.lnk"
$Kept = 'token 還留在 Windows 認證管理員。不裝了的話，執行 uninstall.ps1 -RemoveTokens 移除，並到 Slack App 後台撤銷。'

Set-Location -LiteralPath $Root
[Console]::OutputEncoding = [Text.Encoding]::UTF8
if ($env:SLACK_APP_TOKEN -or $env:SLACK_BOT_TOKEN) { throw '這個視窗裡有 Slack token 環境變數，請開一個全新的 PowerShell。' }
if (-not (Test-Path -LiteralPath (Join-Path $Root 'service.json'))) {
    throw '找不到 service.json。請先把 service.example.json 複製成 service.json，再填入你的設定。'
}

Write-Host '[1/5] 準備 Python 環境並離線檢查...' -ForegroundColor Cyan
if (-not (Test-Path -LiteralPath $Py)) {
    if ($Python) { & $Python -m venv (Join-Path $Root '.venv') } else { & py -3 -m venv (Join-Path $Root '.venv') }
    if ($LASTEXITCODE -ne 0) { throw '無法建立 .venv，停止安裝。' }
}
& $Py -E -s -c "import importlib.util, sys; sys.exit(importlib.util.find_spec('slack_sdk') is None)"
if ($LASTEXITCODE -ne 0) {
    & $Py -m pip install --disable-pip-version-check --only-binary :all: --require-hashes -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw '套件沒有裝好，停止安裝。確認網路後可以直接重試。' }
}
& $Py -E -s -B -m unittest -q
if ($LASTEXITCODE -ne 0) { throw '離線測試沒過，停止安裝。' }
& $Py -E -s -B service.py doctor
if ($LASTEXITCODE -ne 0) { throw '設定、CLI 或 Slack SDK 檢查沒過，停止安裝。' }
if ($CheckOnly) { Write-Host '離線檢查通過。沒有動 token 或排程。' -ForegroundColor Green; return }

Write-Host '[2/5] 確認安裝' -ForegroundColor Cyan
$task = Get-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -ErrorAction SilentlyContinue
$owners = @()
if ($task) { $owners += $task.Actions[0].Execute }
if (Test-Path -LiteralPath $Lnk) { $owners += (New-Object -ComObject WScript.Shell).CreateShortcut($Lnk).TargetPath }
if ($owners | Where-Object { $_ -ine $PyW }) { throw '這台電腦已經有另一個資料夾的 Agent Desk 在自動啟動，沒有動它。請先到那個資料夾執行 uninstall.ps1。' }
if ((& $Py -E -s -B service.py status | ConvertFrom-Json).stop_marker) { throw '之前執行過停止或移除。確認要再啟用，請先執行 .\.venv\Scripts\python.exe service.py resume，再重新安裝。' }
Write-Host '接下來會：'
Write-Host '  1. 請你貼上兩個 Slack token，存進 Windows 認證管理員（以前存過的會沿用），再連到 Slack 驗證（不發訊息）。'
Write-Host "  2. 設定自動啟動「$TaskPath$TaskName」：你登入 Windows 時以你的帳號在背景執行，不需要系統管理員。"
if ((Read-Host '輸入 INSTALL 確認安裝，直接按 Enter 取消') -cne 'INSTALL') { Write-Host '已取消。這次沒有存 token，也沒有設定自動啟動。'; return }

Write-Host '[3/5] Slack token（同一個 Windows 帳號執行的程式讀得到，其他帳號讀不到）' -ForegroundColor Cyan
& $Py -E -s -B vault.py repair
& $Py -E -s -B vault.py status
if ($LASTEXITCODE -ne 0) {
    Write-Host '到 https://api.slack.com/apps 打開你的 Slack App，取得兩個 token：'
    Write-Host '  xapp- 開頭：Basic Information -> App-Level Tokens（權限 connections:write）'
    Write-Host '  xoxb- 開頭：OAuth & Permissions -> Bot User OAuth Token'
    Write-Host '貼上時畫面不會顯示任何字，貼完直接按 Enter。不要貼到 Slack 或任何對話。'
    & $Py -E -s -B vault.py set
    if ($LASTEXITCODE -ne 0) { throw "token 沒有存好，停止安裝。如果已經貼過其中一個，$Kept" }
} else { Write-Host '已經存過 token，沿用。' }

Write-Host '[4/5] 驗證 token（不發訊息）...' -ForegroundColor Cyan
& $Py -E -s -B service.py check-slack
if ($LASTEXITCODE -ne 0) {
    Write-Host '上面寫 FAIL 的那個 token 不被 Slack 接受，或和 service.json 的 ID 不符。ID 填錯就按 Ctrl+C 離開，改好再重新安裝；token 貼錯就重新輸入兩個：'
    & $Py -E -s -B vault.py set
    if ($LASTEXITCODE -ne 0) { throw "token 沒有存好，停止安裝。$Kept" }
    & $Py -E -s -B service.py check-slack
    if ($LASTEXITCODE -ne 0) { throw "token 仍然驗證失敗，停止安裝。請核對 Slack App 頁面和 service.json。$Kept" }
}

Write-Host '[5/5] 設定自動啟動，等待連上 Slack...' -ForegroundColor Cyan
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$run = "-E -s -B `"$Root\service.py`" run"
$action = New-ScheduledTaskAction -Execute $PyW -Argument $run -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $me
$principal = New-ScheduledTaskPrincipal -UserId $me -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 5 -RestartInterval (New-TimeSpan -Minutes 1)
try {
    Register-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
        -Settings $settings -Description 'Slack Agent Desk: Slack -> Claude Code / Codex / Antigravity' -Force:([bool]$task) | Out-Null
    Start-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName
    Write-Host "已建立並啟動工作排程 $TaskPath$TaskName。"
} catch {
    # 部分 Windows 設定不允許一般使用者建立登入觸發的排程；改用「啟動」資料夾捷徑，效果相同。
    $s = (New-Object -ComObject WScript.Shell).CreateShortcut($Lnk)
    $s.TargetPath = $PyW
    $s.Arguments = $run
    $s.WorkingDirectory = $Root
    $s.Description = 'Slack Agent Desk'
    $s.Save()
    Start-Process -FilePath $PyW -ArgumentList $run -WorkingDirectory $Root -WindowStyle Hidden
    Write-Host "工作排程被系統拒絕（$($_.Exception.Message)），改用啟動資料夾捷徑：$Lnk，並已啟動。"
}

$ok = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Seconds 2
    $snap = & $Py -E -s -B service.py status | ConvertFrom-Json
    if ($snap.service -eq 'running' -and $snap.slack -eq 'connected') { $ok = $true; break }
    if ($snap.slack -eq 'auth_error' -and $snap.service -ne 'running') { break }
}
& $Py -E -s -B service.py status
if ($ok) {
    Write-Host '安裝完成，已在背景運作並連上 Slack。到你設定的頻道打 !help 看用法。' -ForegroundColor Green
} else {
    Write-Host '自動啟動已經設定好，但還沒連上 Slack。記錄在 %LOCALAPPDATA%\slack-agent-desk\runtime\service.log（求助時不要貼 token）。不想用了就執行 uninstall.ps1。' -ForegroundColor Yellow
}
