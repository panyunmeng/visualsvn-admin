# Console database backup: consistent online copy of admin.db plus bootstrap.
# Run by install.ps1 before upgrades and by the daily scheduled task.
[CmdletBinding()]
param(
    [string]$Python = 'C:\Program Files\Python312\python.exe',
    [string]$DataDir = 'C:\ProgramData\VisualSVN Server\admin',
    [string]$OutDir = 'C:\ProgramData\VisualSVN Server\admin-backup\db',
    [int]$Keep = 14
)

$ErrorActionPreference = 'Stop'

$NotifyScript = Join-Path $PSScriptRoot 'notify.ps1'
function Send-BackupAlert([string]$Message) {
    if (Test-Path $NotifyScript) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $NotifyScript -Message $Message -Level danger -EventId 4100 -Target 'console-db' | Out-Null
    }
}
trap {
    Send-BackupAlert "控制台数据库备份失败: $($_.Exception.Message)"
    exit 1
}


$db = Join-Path $DataDir 'admin.db'
if (-not (Test-Path $db)) {
    Write-Host "[!] 没有 admin.db，跳过备份" -ForegroundColor Yellow
    exit 0
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$target = Join-Path $OutDir "$stamp.db"

& $Python -c "import sqlite3,sys; src=sqlite3.connect(sys.argv[1]); dst=sqlite3.connect(sys.argv[2]); src.backup(dst); dst.close(); src.close()" $db $target
if ($LASTEXITCODE -ne 0) { throw 'admin.db 备份失败' }

# integrity: a backup that does not pass quick_check is worthless
$check = & $Python -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print(c.execute('PRAGMA quick_check').fetchone()[0])" $target
if ("$check".Trim() -ne 'ok') { throw "备份完整性校验失败：$check" }

Copy-Item $target (Join-Path $OutDir 'latest.db') -Force
$bootstrap = Join-Path $DataDir 'bootstrap.json'
if (Test-Path $bootstrap) { Copy-Item $bootstrap (Join-Path $OutDir "bootstrap-$stamp.json") -Force }

# retention: keep the newest $Keep backups
$files = Get-ChildItem $OutDir -Filter '*.db' | Where-Object { $_.Name -ne 'latest.db' } | Sort-Object LastWriteTime -Descending
if ($files.Count -gt $Keep) {
    $files | Select-Object -Skip $Keep | ForEach-Object { Remove-Item $_.FullName -Force }
}
foreach ($file in Get-ChildItem $OutDir -Filter 'bootstrap-*.json' | Sort-Object LastWriteTime -Descending | Select-Object -Skip $Keep) {
    Remove-Item $file.FullName -Force
}

Write-Host "[+] 控制台数据库已备份：$target" -ForegroundColor Green
