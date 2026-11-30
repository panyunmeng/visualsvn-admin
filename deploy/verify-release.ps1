# Verify a release zip before deploying it: hash, layout, forbidden secrets, syntax.
# Usage:  .\verify-release.ps1 -ZipPath C:\vsadmin-release\vsadmin-<version>.zip
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$ZipPath,
    [string]$ExpectedSha = '',
    [string]$Python = 'C:\Program Files\Python312\python.exe',
    [string]$ReportJson = ''
)

$ErrorActionPreference = 'Stop'

# host 与验收机/生产的 Python 安装版本不同（312 是装机版，314 是宿主机的）。
# 显式 -Python 优先；找不到就回落常见路径，否则第 8 项语法校验会以非零退出把
# 一个本来完整的包判成不合格。
if (-not (Test-Path -LiteralPath $Python)) {
    foreach ($cand in @('C:\Program Files\Python312\python.exe', 'C:\Program Files\Python314\python.exe')) {
        if (Test-Path -LiteralPath $cand) { $Python = $cand; break }
    }
}
if (-not (Test-Path -LiteralPath $Python)) { throw "找不到 Python，请用 -Python 指定解释器路径" }

$checks = @()
function Add-Check([string]$Name, [bool]$Ok, [string]$Detail) {
    $script:checks += [pscustomobject]@{ name = $Name; ok = $Ok; detail = $Detail }
    $label = if ($Ok) { '[PASS]' } else { '[FAIL]' }
    Write-Host ("{0} {1} {2}" -f $label, $Name, $Detail)
}
if (-not (Test-Path $ZipPath)) { throw "zip 不存在：$ZipPath" }
$actualSha = (Get-FileHash -Algorithm SHA256 $ZipPath).Hash.ToLower()
if (-not $ExpectedSha -and (Test-Path ($ZipPath + '.sha256'))) {
    $ExpectedSha = ((Get-Content ($ZipPath + '.sha256') -Raw) -split '\s+')[0].Trim().ToLower()
}
Add-Check 'sha256 匹配' ((-not $ExpectedSha) -or ($ExpectedSha -eq $actualSha)) ($actualSha.Substring(0, 16))

$stage = Join-Path $env:TEMP ('verify-release-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $stage | Out-Null
try {
    Expand-Archive -Path $ZipPath -DestinationPath $stage -Force
    $root = Get-ChildItem $stage -Directory | Select-Object -First 1
    if (-not $root) { throw 'zip 内没有顶层目录' }
    $base = $root.FullName
    $required = @(
        'backend\run.py', 'backend\app.py', 'backend\store.py', 'backend\vendor\flask\__init__.py',
        'webui\admin\index.html', 'webui\admin\static\app.js', 'webui\admin\static\styles.css',
        'deploy\install.ps1', 'deploy\preflight.ps1', 'deploy\backup-console.ps1',
        'deploy\verify-install.ps1',
        'deploy\watchdog.ps1', 'deploy\site-probe.ps1', 'deploy\package-release.ps1',
        'deploy\notify.ps1', 'deploy\capacity-check.ps1', 'deploy\httpd-admin.conf',
        'docs\version-manifest.md', 'README.md', 'VERSION'
    )
    $missing = @($required | Where-Object { -not (Test-Path (Join-Path $base $_)) })
    Add-Check '关键文件齐全' ($missing.Count -eq 0) ($missing -join ', ')

    $versionText = ''
    $versionFile = Join-Path $base 'VERSION'
    if (Test-Path $versionFile) { $versionText = (Get-Content $versionFile -Raw).Trim() }
    $zipLeaf = Split-Path $ZipPath -Leaf
    Add-Check 'VERSION 与包名一致' ($versionText -match '^\d+\.\d+\.\d+(-(alpha|beta|rc)([.-]?\d+)?)?$' -and
        $zipLeaf -eq ("vsadmin-$versionText.zip")) "version=$versionText zip=$zipLeaf"

    $allFiles = Get-ChildItem $base -Recurse -File
    $forbidden = @($allFiles | Where-Object {
        $_.Name -match '^(admin\.db|console-token\.txt|notify-webhook\.txt)$' -or
        $_.Extension -eq '.dump' -or $_.FullName -match '\\backups\\'
    })
    Add-Check '无密钥/备份文件' ($forbidden.Count -eq 0) ((@($forbidden | ForEach-Object { $_.Name }) | Select-Object -First 5) -join ', ')

    $template = Get-Content (Join-Path $base 'deploy\httpd-admin.conf') -Raw
    Add-Check 'Apache 审计模块已声明' ($template -match 'LoadModule log_config_module') ''
    $installer = Get-Content (Join-Path $base 'deploy\install.ps1') -Raw
    Add-Check '安装器包含回滚证据写入' ($installer -match 'rollback_tested') ''
    # Parenthesised concatenation is required inside @(...): without it
    # PowerShell splits each `set "VAR=value"` into three array elements and the
    # generated wrapper env lines break (C:/D: token mismatch on production).
    $wrapperParen = $installer.Contains("('set `"VSVSN_REPOS_ROOT='") -and
        $installer.Contains("('set `"VSVSN_ADMIN_DATA='")
    $rootCast = $installer.Contains('((Get-SvnServerConfiguration).RepositoriesRoot)')
    Add-Check '安装器 wrapper 行/仓库根转换已修复' ($wrapperParen -and $rootCast) "wrapper=$wrapperParen rootCast=$rootCast"

    $pyFiles = @($allFiles | Where-Object { $_.Extension -eq '.py' -and $_.FullName -notmatch '\\vendor\\' })
    $compileErrors = @()
    foreach ($file in $pyFiles) {
        & $Python -m py_compile $file.FullName
        if ($LASTEXITCODE -ne 0) { $compileErrors += $file.Name }
    }
    Add-Check 'Python 语法可编译' ($compileErrors.Count -eq 0) ($compileErrors -join ', ')

    $fileCount = $allFiles.Count
    $summary = [ordered]@{
        zip = $ZipPath
        sha256 = $actualSha
        file_count = $fileCount
        checked_at = (Get-Date).ToString('o')
        checks = $checks
        ok = (@($checks | Where-Object { -not $_.ok }).Count -eq 0)
    }
    if ($ReportJson) {
        $summary | ConvertTo-Json -Depth 4 | Set-Content -Path $ReportJson -Encoding UTF8
    }
    Write-Host ""
    Write-Host ("== release verify: {0}/{1} 通过, files={2} ==" -f @($checks | Where-Object { $_.ok }).Count, $checks.Count, $fileCount)
    if (-not $summary.ok) { exit 1 }
} finally {
    Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
}
