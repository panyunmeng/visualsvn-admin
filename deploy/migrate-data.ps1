# Migrate the console data directory from C: to D: (production keeps all data on D:).
# Stops the console, copies admin.db via SQLite backup, copies recycle/backups/
# reports/templates, rewrites absolute paths in the database, keeps the source.
#
# Usage (admin PowerShell):
#   .\migrate-data.ps1 -From "C:\ProgramData\VisualSVN Server\admin" -To "D:\VSAdminData"
#
# Then install with:
#   install.ps1 ... -DataDir "D:\VSAdminData" -BackupRoot "D:\VSAdminBackup"
[CmdletBinding()]
param(
    [string]$From = 'C:\ProgramData\VisualSVN Server\admin',
    [string]$To = 'D:\VSAdminData',
    [string]$Python = 'C:\Program Files\Python312\python.exe',
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$TaskName = 'VisualSVN Admin Console'

function Write-Step($msg) { Write-Host "[+] $msg" -ForegroundColor Cyan }
function Write-Warn($msg) { Write-Host "[!] $msg" -ForegroundColor Yellow }

if (-not (Test-Path (Join-Path $From 'admin.db'))) { throw "源数据目录没有 admin.db：$From" }
if ($From -eq $To) { throw '源目录和目标目录相同，无需迁移' }
if ((Test-Path (Join-Path $To 'admin.db')) -and -not $Force) {
    throw "目标目录已有 admin.db：$To。确认覆盖请加 -Force（会先备份目标库）。"
}

Write-Step "停止控制台任务（若存在）"
try { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue } catch { }
for ($i = 0; $i -lt 30; $i++) {
    if (-not (Get-NetTCPConnection -LocalPort 8099 -State Listen -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 500
}

New-Item -ItemType Directory -Force -Path $To, "$To\recycle", "$To\backups", "$To\reports", "$To\templates", "$To\staging" | Out-Null

if (Test-Path (Join-Path $To 'admin.db')) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    Copy-Item (Join-Path $To 'admin.db') (Join-Path $To "admin.db.before-migrate-$stamp") -Force
}

Write-Step "复制 admin.db（SQLite 在线备份，WAL 安全）"
& $Python -c "import sqlite3,sys; s=sqlite3.connect(sys.argv[1]); d=sqlite3.connect(sys.argv[2]); s.backup(d); d.close(); s.close()" (Join-Path $From 'admin.db') (Join-Path $To 'admin.db')
if ($LASTEXITCODE -ne 0) { throw '复制 admin.db 失败' }

foreach ($sub in @('recycle', 'backups', 'reports', 'templates')) {
    $src = Join-Path $From $sub
    if (Test-Path $src) {
        Write-Step "复制 $sub"
        robocopy $src (Join-Path $To $sub) /E /NFL /NDL /NJH /NJS /NP | Out-Null
        if ($LASTEXITCODE -ge 8) { throw "robocopy $sub 失败：$LASTEXITCODE" }
    }
}
$bootstrap = Join-Path $From 'bootstrap.json'
if (Test-Path $bootstrap) { Copy-Item $bootstrap (Join-Path $To 'bootstrap.json') -Force }

Write-Step "改写数据库里的绝对路径（recycle/backups）"
$rewrite = Join-Path $env:TEMP ("vsadmin-rewrite-" + [guid]::NewGuid().ToString('N') + '.py')
$code = @'
import sqlite3
import sys

db, old, new = sys.argv[1], sys.argv[2].rstrip("\\"), sys.argv[3].rstrip("\\")
conn = sqlite3.connect(db)
for table in ("recycle", "backups"):
    try:
        cur = conn.execute(
            f"UPDATE {table} SET path = ? || substr(path, ?) WHERE path LIKE ?",
            (new, len(old) + 1, old + "\\%"),
        )
        print(f"{table}: {cur.rowcount} row(s)")
    except sqlite3.OperationalError as exc:
        print(f"{table}: skipped ({exc})")
conn.commit()
conn.close()
'@
[System.IO.File]::WriteAllText($rewrite, $code, (New-Object System.Text.UTF8Encoding($false)))
try {
    & $Python $rewrite (Join-Path $To 'admin.db') $From $To
    if ($LASTEXITCODE -ne 0) { throw '路径改写失败' }
} finally {
    Remove-Item $rewrite -Force -ErrorAction SilentlyContinue
}

$db = Join-Path $To 'admin.db'
$check = & $Python -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print('admins', c.execute('select count(*) from admins').fetchone()[0], 'audit', c.execute('select count(*) from audit').fetchone()[0], 'recycle', c.execute('select count(*) from recycle').fetchone()[0], 'backups', c.execute('select count(*) from backups').fetchone()[0])" $db
Write-Step "目标库：$check"
Write-Host ''
Write-Host '迁移完成。源目录保留在原处作为回退。' -ForegroundColor Green
Write-Host "下一步：install.ps1 ... -DataDir `"$To`" -BackupRoot `"$(Join-Path (Split-Path $To -Parent) 'VSAdminBackup')`" -NativeShell" -ForegroundColor Green
