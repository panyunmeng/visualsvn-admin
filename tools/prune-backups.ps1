# 安装备份保留策略：D:\VSAdminBackup\<yyyyMMdd-HHmmss> 每装一版留一份，不设上限会持续膨胀。
# 只处理命名符合时间戳的目录，其他文件/目录一律不动；默认保留最近 10 份。
# 删除优先走统一回收站（可还原）；没有回收站工具时移到 %TEMP% 隔离目录，不直接永久删除。
param(
    [string]$BackupRoot = 'D:\VSAdminBackup',
    [int]$Keep = 10,
    [switch]$DryRun
)

$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8

function Get-Backups {
    if (-not (Test-Path -LiteralPath $BackupRoot)) { return @() }
    @(Get-ChildItem -LiteralPath $BackupRoot -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^\d{8}-\d{6}$' } |
        Sort-Object Name -Descending)
}

function Get-SizeMB($dir) {
    $sum = (Get-ChildItem -LiteralPath $dir.FullName -Recurse -File -ErrorAction SilentlyContinue |
        Measure-Object Length -Sum).Sum
    if ($sum) { [math]::Round($sum / 1MB, 1) } else { 0 }
}

$all = Get-Backups
Write-Output ("备份目录：{0}，发现 {1} 份（保留最近 {2} 份）" -f $BackupRoot, $all.Count, $Keep)
if ($all.Count -eq 0) { Write-Output '没有可处理的备份'; exit 0 }

$keepSet = @($all | Select-Object -First ([Math]::Max(1, $Keep)))
$drop = @($all | Where-Object { $keepSet -notcontains $_ })
Write-Output ("保留：{0}" -f (($keepSet | ForEach-Object { $_.Name }) -join ', '))
if ($drop.Count -eq 0) { Write-Output '无需清理'; exit 0 }

$removed = 0
$totalMB = 0
foreach ($dir in $drop) {
    $mb = Get-SizeMB $dir
    $totalMB += $mb
    if ($DryRun) {
        Write-Output ("[dry-run] 将清理 {0} ({1} MB)" -f $dir.Name, $mb)
        continue
    }
    try {
        $recycle = if ($env:RECYCLE_TOOL) { $env:RECYCLE_TOOL } else { Join-Path $env:USERPROFILE '.agents\tools\recycle.ps1' }
        if (Test-Path $recycle) {
            & pwsh -NoProfile -File $recycle -Path $dir.FullName | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "recycle.ps1 exit=$LASTEXITCODE" }
        } else {
            $trash = Join-Path $env:TEMP ("vsadmin-backup-prune-" + (Get-Date -Format 'yyyyMMdd-HHmmss'))
            New-Item -ItemType Directory -Path $trash -Force | Out-Null
            Move-Item -LiteralPath $dir.FullName -Destination $trash -Force
        }
        $removed++
    } catch {
        Write-Output ("清理失败 {0}: {1}" -f $dir.Name, $_.Exception.Message)
    }
}
Write-Output ("清理 {0} 份，约 {1} MB（DryRun={2}）" -f $removed, $totalMB, $DryRun.IsPresent)
exit 0
