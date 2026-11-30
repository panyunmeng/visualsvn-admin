<#
.SYNOPSIS
    Removes the VisualSVN Admin Console and restores the original web UI.

.DESCRIPTION
    Stops the console task, removes the Apache wiring, restores the most recent
    backup of WebUI/htdocs, and optionally deletes the application directory.
    Repository data and the console database (admins, audit, recycle bin) are
    never deleted unless -PurgeData is given.

.EXAMPLE
    .\uninstall.ps1 -RestoreFrom 'C:\ProgramData\VisualSVN Server\admin-backup\20260101-120000'
#>
[CmdletBinding()]
param(
    [string]$InstallRoot = 'C:\ProgramData\VisualSVN Server\vsadmin',
    [string]$RestoreFrom = '',
    [switch]$PurgeData,
    [switch]$PurgeRecycle
)

$ErrorActionPreference = 'Stop'
$VS = 'C:\Program Files\VisualSVN Server'
$WebUI = Join-Path $VS 'WebUI'
$Htdocs = Join-Path $VS 'htdocs'
$CustomConf = Join-Path $VS 'conf\httpd-custom.conf'
$TaskName = 'VisualSVN Admin Console'
$marker = '# --- VisualSVN Admin Console (managed by deploy/install.ps1) ---'

function Write-Step($msg) { Write-Host "[+] $msg" -ForegroundColor Cyan }

Write-Step 'Stopping console task'
if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
}

Write-Step 'Removing Apache wiring'
if (Test-Path $CustomConf) {
    $current = Get-Content $CustomConf -Raw
    $keep = ''
    if ($current -match '(?s)^(.*?)' + [regex]::Escape($marker)) { $keep = $Matches[1].TrimEnd() }
    Set-Content -LiteralPath $CustomConf -Value $keep -Encoding utf8
}

if ($RestoreFrom -and (Test-Path $RestoreFrom)) {
    Write-Step "Restoring web assets from $RestoreFrom"
    robocopy (Join-Path $RestoreFrom 'WebUI') $WebUI /E /NFL /NDL /NJH /NJS /NP | Out-Null
    robocopy (Join-Path $RestoreFrom 'htdocs') $Htdocs /E /NFL /NDL /NJH /NJS /NP | Out-Null
    if (Test-Path (Join-Path $RestoreFrom 'httpd-custom.conf')) {
        Copy-Item (Join-Path $RestoreFrom 'httpd-custom.conf') $CustomConf -Force
    }
} else {
    Write-Host '     (未指定 -RestoreFrom：只移除管理台接线，WebUI 保持不变)' -ForegroundColor DarkGray
}

Write-Step 'Restarting VisualSVN Server'
Restart-Service VisualSVNServer -Force
Start-Sleep -Seconds 3

# remove the daily backup task as well
$BackupTask = 'VisualSVN Admin Console Backup'
if (Get-ScheduledTask -TaskName $BackupTask -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $BackupTask -Confirm:$false
}
$WatchdogTask = 'VisualSVN Admin Console Watchdog'
if (Get-ScheduledTask -TaskName $WatchdogTask -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $WatchdogTask -Confirm:$false
}

# environment variables set by install.ps1 must not leak into the next version
foreach ($name in @('VSVSN_TEMPLATE_DIRS', 'VSVSN_ADMIN_PORT')) {
    $current = [Environment]::GetEnvironmentVariable($name, 'Machine')
    if ($current) { [Environment]::SetEnvironmentVariable($name, '', 'Machine') }
}

$data = 'C:\ProgramData\VisualSVN Server\admin'
if ($PurgeData) {
    # The recycle folder holds the only copy of repositories deleted through the
    # console and admin.db holds the audit trail, so archiving - not deleting - is
    # the default. A second switch is required to accept losing the recycle bin.
    $recycled = @()
    $recycleDir = Join-Path $data 'recycle'
    if (Test-Path $recycleDir) { $recycled = @(Get-ChildItem $recycleDir -Directory -ErrorAction SilentlyContinue) }
    $backups = @()
    $backupDir = Join-Path $data 'backups'
    if (Test-Path $backupDir) { $backups = @(Get-ChildItem $backupDir -ErrorAction SilentlyContinue) }
    if (($recycled.Count -gt 0 -or $backups.Count -gt 0) -and -not $PurgeRecycle) {
        Write-Host "[!] 回收站/备份中仍有数据，拒绝直接清除：" -ForegroundColor Yellow
        foreach ($item in $recycled) { Write-Host "    回收站: $($item.Name)" }
        foreach ($item in $backups) { Write-Host "    备份:   $($item.Name)" }
        throw '如确认放弃这些可恢复数据，请追加 -PurgeRecycle 再执行一次。'
    }
    Write-Step 'Archiving application and data'
    $archive = "C:\ProgramData\VisualSVN Server\admin-backup\purged-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
    New-Item -ItemType Directory -Force -Path $archive | Out-Null
    if (Test-Path $InstallRoot) { Move-Item $InstallRoot (Join-Path $archive 'app') }
    if (Test-Path $data) { Move-Item $data (Join-Path $archive 'admin') }
    Write-Host "     已归档到：$archive（未删除，可手动恢复）" -ForegroundColor DarkGray
} else {
    Write-Host "     应用目录保留：$InstallRoot（如需清除请加 -PurgeData）" -ForegroundColor DarkGray
    Write-Host "     数据目录保留：$data（回收站/备份/审计都在这里）" -ForegroundColor DarkGray
}

Write-Host '卸载完成' -ForegroundColor Green
