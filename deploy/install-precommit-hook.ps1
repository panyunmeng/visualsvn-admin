#requires -Version 5.1
<#
.SYNOPSIS
  rc23 提交前置拦截：按仓安装/卸载薄 wrapper 与策略文件（默认 warn，可回滚）。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File deploy\install-precommit-hook.ps1 `
    -ReposRoot D:\SVNRepo -Repos "26218_xxx" -Mode warn -DataDir D:\VSAdminData
  ... -DryRun
  ... -Repos "26218_xxx" -Uninstall
#>
[CmdletBinding()]
param(
    [string]$ReposRoot = 'D:\SVNRepo',
    [string[]]$Repos = @(),
    [switch]$All,
    [ValidateSet('warn', 'block')]
    [string]$Mode = 'warn',
    [string]$DataDir = 'D:\VSAdminData',
    [string]$PackageRoot = "",
    [string]$PythonPath = 'C:\Program Files\Python312\python.exe',
    [switch]$DryRun,
    [switch]$Uninstall
)

$ErrorActionPreference = 'Stop'
$Stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
if (-not $PackageRoot) { $PackageRoot = Split-Path -Parent $PSScriptRoot }
$HooksDir = Join-Path $DataDir 'hooks'
$LogsDir = Join-Path $DataDir 'logs'
$GuardPath = Join-Path $HooksDir 'precommit-guard.ps1'
$PolicyPath = Join-Path $HooksDir 'precommit-policy.json'
$Powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$Failures = New-Object System.Collections.ArrayList

function Write-Step($Text) { Write-Host ("[precommit] " + $Text) }

function Resolve-Repos {
    $names = @()
    if ($All) {
        $names = Get-ChildItem $ReposRoot -Directory |
            Where-Object { Test-Path (Join-Path $_.FullName 'format') } |
            Select-Object -ExpandProperty Name
    } elseif ($Repos.Count -gt 0) {
        $names = $Repos
    }
    $resolved = @()
    foreach ($name in $names) {
        $path = if (Test-Path $name) { $name } else { Join-Path $ReposRoot $name }
        if (-not (Test-Path (Join-Path $path 'format'))) {
            [void]$Failures.Add("仓库不存在或不是 SVN 仓库：$path")
            continue
        }
        $resolved += $path
    }
    return $resolved
}

function Install-Guard {
    if (-not (Test-Path $HooksDir)) {
        if ($DryRun) { Write-Step "[dry-run] 创建 $HooksDir" }
        else { New-Item -ItemType Directory -Force -Path $HooksDir | Out-Null }
    }
    $sourceGuard = Join-Path $PackageRoot 'tools\precommit-guard.ps1'
    $sourceCli = Join-Path $PackageRoot 'backend\precommit_message.py'
    $sourceRules = Join-Path $PackageRoot 'backend\commit_quality.py'
    foreach ($item in @($sourceGuard, $sourceCli, $sourceRules)) {
        if (-not (Test-Path $item)) { throw "安装包缺少文件：$item" }
    }
    if ($DryRun) {
        Write-Step "[dry-run] 复制 guard/消息规则到 $HooksDir"
    } else {
        Copy-Item $sourceGuard $GuardPath -Force
        Copy-Item $sourceCli (Join-Path $HooksDir 'precommit_message.py') -Force
        Copy-Item $sourceRules (Join-Path $HooksDir 'commit_quality.py') -Force
        $sample = Join-Path $PackageRoot 'deploy\precommit-policy.sample.json'
        if (-not (Test-Path $PolicyPath)) {
            Copy-Item $sample $PolicyPath -Force
        }
        $policy = [System.IO.File]::ReadAllText($PolicyPath, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
        $policy.mode = $Mode
        $policy.python = $PythonPath
        $policy | Add-Member -NotePropertyName message_cli `
            -NotePropertyValue (Join-Path $HooksDir 'precommit_message.py') -Force
        $json = $policy | ConvertTo-Json -Depth 8
        [System.IO.File]::WriteAllText($PolicyPath, $json,
            (New-Object System.Text.UTF8Encoding($false)))
    }
    # 钩子以服务账号（NETWORK SERVICE）运行：给 hooks 读、logs 写权限
    if (-not $DryRun) {
        try {
            if (-not (Test-Path $LogsDir)) { New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null }
            icacls $HooksDir /grant 'NETWORK SERVICE:(OI)(CI)R' | Out-Null
            icacls $LogsDir /grant 'NETWORK SERVICE:(OI)(CI)M' | Out-Null
        } catch { Write-Step ("ACL 设置失败（提交时可能无法写审计）：" + $_.Exception.Message) }
    }
}

function Write-Wrapper($RepoPath) {
    $repoHooks = Join-Path $RepoPath 'hooks'
    if (-not (Test-Path $repoHooks)) { New-Item -ItemType Directory -Force -Path $repoHooks | Out-Null }
    $target = Join-Path $repoHooks 'pre-commit.cmd'
    foreach ($existing in @($target, (Join-Path $repoHooks 'pre-commit.bat'))) {
        if (Test-Path $existing) {
            $backup = "$existing.bak-$Stamp"
            if ($DryRun) { Write-Step "[dry-run] 备份 $existing -> $backup" }
            else { Copy-Item $existing $backup -Force }
        }
    }
    $lines = @(
        '@echo off',
        'chcp 65001 >nul 2>nul',
        'setlocal',
        ('"' + $Powershell + '" -NoProfile -ExecutionPolicy Bypass -File "' + $GuardPath + '" -RepoPath "%~1" -Txn "%~2" -DataDir "' + $DataDir + '"'),
        'exit /b %ERRORLEVEL%'
    )
    $content = ($lines -join "`r`n") + "`r`n"
    # 内容相同就跳过：批量重跑时既不产生 .bak 垃圾，也不改变 hooks 的 mtime
    if ((Test-Path $target) -and -not $DryRun) {
        $existing = [System.IO.File]::ReadAllText($target)
        if ($existing -eq $content) {
            Write-Step ("已是最新，跳过：" + $target)
            return $target
        }
    }
    if ($DryRun) { Write-Step "[dry-run] 写入 wrapper：$target" }
    else {
        [System.IO.File]::WriteAllText($target, $content, (New-Object System.Text.UTF8Encoding($false)))
    }
    return $target
}

function Uninstall-Wrapper($RepoPath) {
    $repoHooks = Join-Path $RepoPath 'hooks'
    $target = Join-Path $repoHooks 'pre-commit.cmd'
    if (Test-Path $target) {
        if ($DryRun) { Write-Step "[dry-run] 删除 $target" }
        else { Remove-Item -LiteralPath $target -Force }
    }
    $backups = @(Get-ChildItem $repoHooks -Filter 'pre-commit.cmd.bak-*' -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending)
    if ($backups.Count -gt 0) {
        if ($DryRun) { Write-Step "[dry-run] 还原 $($backups[0].FullName)" }
        else { Copy-Item $backups[0].FullName $target -Force }
    } else {
        Write-Step "没有旧钩子备份，保持无 pre-commit（$RepoPath）"
    }
}

function Test-Guard {
    $parse = & $Powershell -NoProfile -Command "`$err=`$null; [void][System.Management.Automation.Language.Parser]::ParseFile('$($GuardPath -replace "'", "''")', [ref]`$null, [ref]`$err); if (`$err.Count -gt 0) { Write-Output ('FAIL ' + `$err[0].Message) } else { Write-Output 'PASS parse' }" 2>&1
    Write-Step ("自检语法：" + ($parse -join ' '))
    if (($parse -join ' ') -notmatch 'PASS parse') { [void]$Failures.Add("guard 语法解析失败"); return }
    $tmpData = Join-Path $env:TEMP ('precommit-selftest-' + [guid]::NewGuid().ToString('N'))
    $tmpGood = Join-Path $tmpData 'good.txt'
    $tmpBad = Join-Path $tmpData 'bad.txt'
    New-Item -ItemType Directory -Force -Path $tmpData | Out-Null
    [System.IO.File]::WriteAllText($tmpGood, '修复 GDJ206 轨道锯电机堵转误报，版本号 R1.2',
        (New-Object System.Text.UTF8Encoding($false)))
    [System.IO.File]::WriteAllText($tmpBad, '', (New-Object System.Text.UTF8Encoding($false)))
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $good = & $Powershell -NoProfile -ExecutionPolicy Bypass -File $GuardPath -Evaluate `
            -MessageFile $tmpGood -ChangedFiles '[]' `
            -RepoName 'audit-lab' -DataDir $tmpData -Mode warn 2>&1
        $goodCode = $LASTEXITCODE
        Write-Step ("自检好消息 exit=$goodCode")
        if ($goodCode -ne 0) { [void]$Failures.Add("guard 自检：合格消息被拦截") }
        $bad = & $Powershell -NoProfile -ExecutionPolicy Bypass -File $GuardPath -Evaluate `
            -MessageFile $tmpBad -ChangedFiles '[]' -RepoName 'audit-lab' -DataDir $tmpData -Mode block 2>&1
        $badCode = $LASTEXITCODE
        Write-Step ("自检空消息（block）exit=$badCode")
        if ($badCode -ne 1) { [void]$Failures.Add("guard 自检：block 模式未拦截空消息") }
    } finally {
        $ErrorActionPreference = $oldEap
        Remove-Item -Recurse -Force $tmpData -ErrorAction SilentlyContinue
    }
}

try {
    if (-not (Test-Path $Powershell)) { throw "找不到 Windows PowerShell：$Powershell" }
    $repoPaths = Resolve-Repos
    if ($repoPaths.Count -eq 0 -and $Failures.Count -eq 0) { throw "没有匹配的仓库（用 -Repos 或 -All）" }
    if ($Uninstall) {
        foreach ($repoPath in $repoPaths) {
            Uninstall-Wrapper $repoPath
            Write-Step ("已卸载：" + $repoPath)
        }
        Write-Step "完成（卸载）。未删除策略/guard，便于再次安装。"
        exit 0
    }
    Install-Guard
    Test-Guard
    foreach ($repoPath in $repoPaths) {
        $wrapper = Write-Wrapper $repoPath
        Write-Step ("已安装：" + $repoPath + " -> " + $wrapper + "（mode=" + $Mode + "）")
    }
    if ($Failures.Count -gt 0) {
        foreach ($item in $Failures) { Write-Host ("FAIL " + $item) }
        exit 1
    }
    Write-Step ("完成：guard=" + $GuardPath + " policy=" + $PolicyPath + " mode=" + $Mode)
    exit 0
} catch {
    Write-Host ("ERROR " + $_.Exception.Message)
    exit 1
}
