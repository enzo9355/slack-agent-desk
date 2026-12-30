param([switch]$RemoveTokens)
# 停止 Slack Agent Desk 並移除自動啟動。資料庫、記錄和結果都保留。
# -RemoveTokens   一併從 Windows 認證管理員移除兩個 Slack token。
$ErrorActionPreference = 'Stop'
$Root = $PSScriptRoot
$Py = Join-Path $Root '.venv\Scripts\python.exe'
$PyW = Join-Path $Root '.venv\Scripts\pythonw.exe'
$TaskPath = '\SlackAgentDesk\'
$TaskName = 'slack-agent-desk'
Set-Location -LiteralPath $Root
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$lnk = Join-Path ([Environment]::GetFolderPath('Startup')) "$TaskName.lnk"
$task = Get-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -ErrorAction SilentlyContinue
$link = Test-Path -LiteralPath $lnk
$owners = @()
if ($task) { $owners += $task.Actions[0].Execute }
if ($link) { $owners += (New-Object -ComObject WScript.Shell).CreateShortcut($lnk).TargetPath }
if ($owners | Where-Object { $_ -ine $PyW }) { throw '自動啟動指向另一個資料夾，什麼都沒有動，請人工檢查。' }
& $Py -E -s -B service.py stop
if ($task) {
    Unregister-ScheduledTask -TaskPath $TaskPath -TaskName $TaskName -Confirm:$false
    Write-Host "已移除工作排程 $TaskPath$TaskName。"
}
if ($link) { Remove-Item -LiteralPath $lnk; Write-Host "已移除啟動捷徑 $lnk。" }
if ($RemoveTokens) { & $Py -E -s -B vault.py delete }
Write-Host '完成。停止標記仍保留；之後要重新安裝，先執行 service.py resume 再跑 install.ps1。'
