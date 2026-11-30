# Build the production version/build manifest (human-readable + machine-readable).
# 每个部署目录都可以不同（验收机/生产都在 D:），路径必须由 install.ps1 传入；
# 默认值只为单独运行脚本时保留旧 C: 布局，不得假设部署就是这个布局。
[CmdletBinding()]
param(
    [string]$OutMarkdown = 'C:\ProgramData\VisualSVN Server\admin\version-manifest.md',
    [string]$OutJson = 'C:\ProgramData\VisualSVN Server\admin\version-manifest.json',
    [string]$DataDir = 'C:\ProgramData\VisualSVN Server\admin',
    [string]$InstallRoot = 'C:\ProgramData\VisualSVN Server\vsadmin',
    [string]$ReposRoot = 'C:\Repositories',
    [string]$Python = 'C:\Program Files\Python312\python.exe',
    [string]$Git = 'C:\vsadmin\tools\MinGit\cmd\git.exe',
    [string]$GitRepo = 'C:\vsadmin',
    [string]$DbBackupDir = 'C:\ProgramData\VisualSVN Server\admin-backup\db',
    [string]$PreviousRoot = '',
    [string]$VsRoot = 'C:\Program Files\VisualSVN Server',
    [switch]$AllowDirty
)

$ErrorActionPreference = 'Continue'
if (-not $PreviousRoot) { $PreviousRoot = "$InstallRoot.previous" }
$vsRoot = $VsRoot
$git = $Git
$dataDir = $DataDir
$installRoot = $InstallRoot
$backupDir = Join-Path $dataDir 'backups'
$dbPath = Join-Path $dataDir 'admin.db'

function Hash-File([string]$Path) {
    if (-not (Test-Path $Path)) { return '' }
    try { return (Get-FileHash -Algorithm SHA256 -Path $Path).Hash.ToLower() } catch { return '' }
}

function Hash-Text([string]$Text) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($Text)
    return ([System.BitConverter]::ToString($sha.ComputeHash($bytes)) -replace '-', '').ToLower()
}

function Sql([string]$Query) {
    $tmp = Join-Path $env:TEMP ('vsq-' + [guid]::NewGuid().ToString('N') + '.sql')
    Set-Content -Path $tmp -Value $Query -Encoding UTF8
    $out = & $python -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); cur=c.execute(sys.argv[2]); rows=cur.fetchall(); print('\n'.join('|'.join(str(v) for v in row) for row in rows))" $dbPath (Get-Content $tmp -Raw) 2>$null
    Remove-Item $tmp -Force -ErrorAction SilentlyContinue
    return ($out | Out-String).Trim()
}

# ---- A deployment ----
$manifest = [ordered]@{}
$manifest.generated_at = (Get-Date).ToString('o')
$manifest.generated_by = "$env:USERDOMAIN\$env:USERNAME"
$manifest.host = $env:COMPUTERNAME
$manifest.timezone = (Get-TimeZone).Id
$os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue
$manifest.os = if ($os) { $os.Caption + ' | ' + $os.Version + ' build ' + $os.BuildNumber } else { 'unknown' }
$manifest.paths = [ordered]@{
    install_root = $installRoot
    data_dir = $dataDir
    repos_root = $ReposRoot
    backup_dir = $backupDir
    staging = (Join-Path $dataDir 'staging')
}

# ---- B source / scripts ----
$commitShort = ''
$commitFull = ''
$branch = ''
$dirtyFiles = @()
if (Test-Path $git) {
    $commitShort = (& $git -C $GitRepo rev-parse --short HEAD 2>$null | Out-String).Trim()
    $commitFull = (& $git -C $GitRepo rev-parse HEAD 2>$null | Out-String).Trim()
    $branch = (& $git -C $GitRepo rev-parse --abbrev-ref HEAD 2>$null | Out-String).Trim()
    $dirtyFiles = @((& $git -C $GitRepo status --porcelain 2>$null | Out-String) -split "`r?`n" | Where-Object { $_ })
}
$manifest.git = [ordered]@{
    commit = $commitShort
    commit_full = $commitFull
    branch = $branch
    dirty = ($dirtyFiles.Count -gt 0)
    dirty_files = @($dirtyFiles | Select-Object -First 30)
    release_ready = ((-not ($dirtyFiles.Count -gt 0)) -or $AllowDirty.IsPresent)
    min_git = (& $git --version 2>$null | Out-String).Trim()
}
$scriptHashes = [ordered]@{}
foreach ($name in @('install.ps1','uninstall.ps1','backup-console.ps1','watchdog.ps1','notify.ps1',
                     'capacity-check.ps1','site-probe.ps1','import-production.ps1','sync-assets.ps1','package-release.ps1','preflight.ps1','verify-release.ps1')) {
    $scriptHashes[$name] = Hash-File (Join-Path $installRoot ('deploy\' + $name))
}
$manifest.scripts_sha256 = $scriptHashes
$manifest.httpd_custom_sha256 = Hash-File (Join-Path $vsRoot 'conf\httpd-custom.conf')
$reqLock = Join-Path $installRoot 'backend\vendor\requirements.lock'
$manifest.requirements_lock_sha256 = Hash-File $reqLock

# ---- C runtime ----
$pyInfo = & $python -c "import platform,sys; print(sys.version.split()[0]+'|'+platform.machine())" 2>$null
$manifest.runtime = [ordered]@{
    python = ($pyInfo | Out-String).Trim()
    python_path = $python
    flask = (& $python -c "import sys; sys.path.insert(0, r'$installRoot\backend\vendor'); from importlib.metadata import version; print(version('flask'))" 2>$null | Out-String).Trim()
    werkzeug = (& $python -c "import sys; sys.path.insert(0, r'$installRoot\backend\vendor'); from importlib.metadata import version; print(version('werkzeug'))" 2>$null | Out-String).Trim()
    jinja2 = (& $python -c "import sys; sys.path.insert(0, r'$installRoot\backend\vendor'); from importlib.metadata import version; print(version('jinja2'))" 2>$null | Out-String).Trim()
    markupsafe = (& $python -c "import sys; sys.path.insert(0, r'$installRoot\backend\vendor'); from importlib.metadata import version; print(version('markupsafe'))" 2>$null | Out-String).Trim()
    waitress = (& $python -c "import sys; sys.path.insert(0, r'$installRoot\backend\vendor'); from importlib.metadata import version; print(version('waitress'))" 2>$null | Out-String).Trim()
    powershell = $PSVersionTable.PSVersion.ToString()
}

# ---- D platform ----
$vsExe = Join-Path $vsRoot 'bin\VisualSVNServer.exe'
$manifest.platform = [ordered]@{
    visualsvn_file_version = if (Test-Path $vsExe) { (Get-Item $vsExe).VersionInfo.FileVersion } else { '' }
    visualsvn_product_version = if (Test-Path $vsExe) { (Get-Item $vsExe).VersionInfo.ProductVersion } else { '' }
    apache = ([regex]::Match(((& (Join-Path $vsRoot 'bin\VisualSVNServer.exe') -v 2>$null | Out-String)), 'Apache/([0-9.]+)')).Groups[1].Value
    svn = (& (Join-Path $vsRoot 'bin\svnadmin.exe') --version --quiet 2>$null | Out-String).Trim()
    windows_build = if ($os) { $os.Version } else { '' }
}

# ---- E data ----
$dbSize = 0
if (Test-Path $dbPath) { $dbSize = (Get-Item $dbPath).Length }
$userVersion = Sql "PRAGMA user_version"
$tableList = Sql "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
$tableCount = (@($tableList -split "`r?`n" | Where-Object { $_ })).Count
$auditCount = Sql "SELECT COUNT(*) FROM audit"
$auditMax = Sql "SELECT COALESCE(MAX(id),0) FROM audit"
$lastBackupFile = Get-ChildItem $DbBackupDir -Filter '*.db' -ErrorAction SilentlyContinue |
    Where-Object { $_.Name -ne 'latest.db' } | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$latestDbCheck = ''
$dbBackupAgeHours = $null
$latestDb = Join-Path $DbBackupDir 'latest.db'
if (Test-Path $latestDb) {
    $dbBackupAgeHours = [math]::Round(((Get-Date) - (Get-Item $latestDb).LastWriteTime).TotalHours, 1)
    $latestDbCheck = (& $python -c "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute('PRAGMA quick_check').fetchone()[0])" $latestDb 2>$null | Out-String).Trim()
}
$repoDirs = @(Get-ChildItem $ReposRoot -Directory -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
$backupRepos = @((Sql "SELECT DISTINCT repo FROM backups") -split "`r?`n" | Where-Object { $_ })
$orphanBackups = @($backupRepos | Where-Object { $repoDirs -notcontains $_ })
$manifest.data = [ordered]@{
    admin_db_bytes = $dbSize
    admin_db_user_version = $userVersion
    table_count = $tableCount
    tables_hash = (Hash-Text $tableList)
    audit_rows = [int]($auditCount -replace '\D', '0')
    audit_last_id = [int]($auditMax -replace '\D', '0')
    latest_db_quick_check = $latestDbCheck
    db_backup_age_hours = $dbBackupAgeHours
    last_backup_file = if ($lastBackupFile) { $lastBackupFile.Name } else { '' }
    last_backup_size = if ($lastBackupFile) { $lastBackupFile.Length } else { 0 }
    orphan_backups = @($orphanBackups | Select-Object -First 30)
    backup_count = [int]((Sql "SELECT COUNT(*) FROM backups") -replace '\D', '')
}

# ---- F cert / ports ----
$pem = Join-Path $vsRoot 'certs\server.pem'
$cert = [ordered]@{}
if (Test-Path $pem) {
    $details = & (Join-Path $vsRoot 'bin\openssl.exe') x509 -in $pem -noout -subject -issuer -dates -serial -fingerprint -sha256 2>$null | Out-String
    $cert.pem = $pem
    $cert.subject = (([regex]::Match($details, 'subject=\s*(.+)')).Groups[1].Value).Trim()
    $cert.issuer = (([regex]::Match($details, 'issuer=\s*(.+)')).Groups[1].Value).Trim()
    $cert.not_before = (([regex]::Match($details, 'notBefore=(.+)')).Groups[1].Value).Trim()
    $cert.not_after = (([regex]::Match($details, 'notAfter=(.+)')).Groups[1].Value).Trim()
    $cert.serial = (([regex]::Match($details, 'serial=(.+)')).Groups[1].Value).Trim()
    $cert.sha256_fingerprint = (([regex]::Match($details, 'SHA256 Fingerprint=(.+)')).Groups[1].Value).Trim()
    if ($cert.issuer -and $cert.subject -and ($cert.issuer.Trim() -eq $cert.subject.Trim())) {
        $cert.self_signed = $true
    } else {
        $cert.self_signed = $false
    }
    if ($cert.not_after) {
        try {
            $daysText = & $python -c "from datetime import datetime,timezone; import sys; print(int((datetime.strptime(sys.argv[1].strip(),'%b %d %H:%M:%S %Y GMT').replace(tzinfo=timezone.utc)-datetime.now(timezone.utc)).total_seconds()//86400))" $cert.not_after 2>$null
            if ($daysText) { $cert.days_left = [int]("$daysText".Trim()) }
        } catch { }
    }
} else { $cert.note = 'N/A (no TLS certificate bound)' }
$manifest.certificate = $cert
$ports = @()
foreach ($port in @(80, 443, 8099)) {
    $conn = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    $ports += [ordered]@{ port = $port; listening = [bool]$conn; local_address = if ($conn) { $conn.LocalAddress } else { '' } }
}
$manifest.ports = $ports

# ---- G scheduled tasks ----
$taskRows = @()
$taskNames = @('VisualSVN Admin Console', 'VisualSVN Admin Console Backup',
               'VisualSVN-Console-CapacityWatch', 'VisualSVN-Console-SiteProbe',
               'VisualSVN Admin Console Watchdog')
foreach ($name in $taskNames) {
    $task = Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
    if (-not $task) { $taskRows += [ordered]@{ name = $name; state = 'missing' }; continue }
    $info = Get-ScheduledTaskInfo -TaskName $name -ErrorAction SilentlyContinue
    $taskRows += [ordered]@{
        name = $name
        state = [string]$task.State
        last_result = $info.LastTaskResult
        last_run = if ($info.LastRunTime) { $info.LastRunTime.ToString('s') } else { '' }
        next_run = if ($info.NextRunTime) { $info.NextRunTime.ToString('s') } else { '' }
        principal = $task.Principal.UserId
        action = (($task.Actions | ForEach-Object { "$($_.Execute) $($_.Arguments)" }) -join ' ')
    }
}
$manifest.scheduled_tasks = $taskRows

# ---- H upgrade/rollback ----
$previous = $PreviousRoot
$manifest.upgrade = [ordered]@{
    previous_exists = (Test-Path $previous)
    previous_app_hash = Hash-File (Join-Path $previous 'backend\app.py')
    current_app_hash = Hash-File (Join-Path $installRoot 'backend\app.py')
    rollback_tested = (Sql "SELECT value FROM meta WHERE key='rollback_tested'")
    install_time = (Get-Item (Join-Path $installRoot 'backend\app.py') -ErrorAction SilentlyContinue).LastWriteTime.ToString('o')
}

# ---- I capacity / ACL ----
function Dir-MB([string]$Path) {
    if (-not (Test-Path $Path)) { return 0 }
    $sum = (Get-ChildItem $Path -Recurse -File -ErrorAction SilentlyContinue | Measure-Object Length -Sum).Sum
    if ($null -eq $sum) { return 0 }
    return [math]::Round($sum / 1MB, 1)
}
$disk = Get-PSDrive -Name C -ErrorAction SilentlyContinue
$aclText = (& icacls $ReposRoot 2>$null | Out-String)
$tokenPath = Join-Path $dataDir 'console-token.txt'
$manifest.capacity = [ordered]@{
    disk_used_gb = if ($disk) { [math]::Round($disk.Used / 1GB, 1) } else { 0 }
    disk_free_gb = if ($disk) { [math]::Round($disk.Free / 1GB, 1) } else { 0 }
    admin_db_mb = [math]::Round($dbSize / 1MB, 1)
    backups_mb = Dir-MB $backupDir
    staging_mb = Dir-MB (Join-Path $dataDir 'staging')
    repos_acl_sha256 = Hash-Text $aclText
    token_file_exists = (Test-Path $tokenPath)
    token_acl_sha256 = if (Test-Path $tokenPath) { Hash-Text ((& icacls $tokenPath 2>$null | Out-String)) } else { '' }
    backup_policies = @((Sql "SELECT name || '|' || target_dir || '|' || keep_count || '/' || keep_days || '|' || last_run FROM backup_policies") -split "`r?`n" | Where-Object { $_ })
}

$json = $manifest | ConvertTo-Json -Depth 8
$tmp = $OutJson + '.tmp'
Set-Content -Path $tmp -Value $json -Encoding UTF8
Move-Item -Path $tmp -Destination $OutJson -Force
$manifest.sha256 = Hash-File $OutJson

# ---- J human-readable ----
$lines = @(
    '# VisualSVN Admin Console 版本与构建清单',
    '',
    ('> 生成时间：' + $manifest.generated_at + '（' + $manifest.generated_by + '@' + $manifest.host + '）'),
    ('> manifest sha256：`' + $manifest.sha256 + '`'),
    '',
    '| 分区 | 项目 | 值 |',
    '| --- | --- | --- |'
)
$lines += "| 源码 | commit | $($manifest.git.commit) ($($manifest.git.branch)) dirty=$($manifest.git.dirty) release_ready=$($manifest.git.release_ready) |"
$lines += "| 源码 | dirty files | $(($manifest.git.dirty_files -join '; ') -replace '\|','/') |"
$lines += "| 运行时 | python | $($manifest.runtime.python) |"
$lines += "| 运行时 | flask / waitress | $($manifest.runtime.flask) / $($manifest.runtime.waitress) |"
$lines += "| 平台 | VisualSVN / Apache / SVN | $($manifest.platform.visualsvn_product_version) / $($manifest.platform.apache) / $($manifest.platform.svn) |"
$lines += "| 数据 | admin.db | $($manifest.data.admin_db_mb)MB user_version=$($manifest.data.admin_db_user_version) tables=$($manifest.data.table_count) |"
$lines += "| 数据 | 最近 DB 备份 | $($manifest.data.last_backup_file) quick_check=$($manifest.data.latest_db_quick_check) |"
$lines += "| 数据 | orphan backups | $(@($manifest.data.orphan_backups) -join ', ') |"
$lines += "| 证书 | subject / 到期 | $($manifest.certificate.subject) / $($manifest.certificate.not_after)（剩 $($manifest.certificate.days_left) 天） |"
$lines += "| 端口 | 监听 | $(($manifest.ports | ForEach-Object { '' + $_.port + '=' + $_.listening }) -join ' ') |"
$lines += "| 任务 | 快照 | $(($manifest.scheduled_tasks | ForEach-Object { $_.name + '=' + $_.state + '/' + $_.last_result }) -join '; ') |"
$lines += "| 回滚 | .previous / 演练 | exists=$($manifest.upgrade.previous_exists) / $($manifest.upgrade.rollback_tested) |"
$lines += "| 容量 | C: 空闲 / backups / staging | $($manifest.capacity.disk_free_gb)GB / $($manifest.capacity.backups_mb)MB / $($manifest.capacity.staging_mb)MB |"
Set-Content -Path $OutMarkdown -Value ($lines -join "`r`n") -Encoding UTF8
Write-Host "[+] manifest: $OutJson ($($manifest.sha256.Substring(0,12))) + $OutMarkdown"
