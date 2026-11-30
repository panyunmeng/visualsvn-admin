# Package a copy-and-deploy release for the production console host.
# Produces:  <OutDir>\vsadmin-<version>.zip   （语义化版本，来自 VERSION 文件，
#            如 0.1.1 / 0.1.1-rc1 / 0.1.1-beta.2）
#            <zip>.sha256
#            <OutDir>\RELEASE-<version>.json
# The zip contains backend (with vendored deps), webui, deploy scripts, docs and
# the version manifest; it never contains admin.db, backups, tokens or secrets.
[CmdletBinding()]
param(
    [string]$SourceRoot = 'C:\vsadmin',
    [string]$OutDir = 'C:\vsadmin-release',
    [string]$GitExe = 'C:\vsadmin\tools\MinGit\cmd\git.exe',
    [string]$Python = 'C:\Program Files\Python312\python.exe',
    [string]$Version = '',
    [switch]$AllowDirty
)

$ErrorActionPreference = 'Stop'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$short = 'unknown'
if (Test-Path $GitExe) {
    $short = (& $GitExe -C $SourceRoot rev-parse --short HEAD 2>$null | Out-String).Trim()
    $status = (& $GitExe -C $SourceRoot status --porcelain 2>$null | Out-String).Trim()
    if ($status -and -not $AllowDirty) {
        throw "working tree is dirty; commit before packaging (or pass -AllowDirty for internal builds)"
    }
}
# 发布包按版本号命名（用户要求）：版本号唯一来源是仓库根目录 VERSION 文件，
# 发布前手动 bump；也可用 -Version v86 临时覆盖。不再用 commit/时间戳命名。
$version = $Version
if (-not $version) {
    $versionFile = Join-Path $SourceRoot 'VERSION'
    if (Test-Path $versionFile) { $version = (Get-Content $versionFile -Raw).Trim() }
}
if (-not $version) { throw "缺少 VERSION 文件：$SourceRoot\VERSION（内容如 0.1.1）" }
if ($version -notmatch '^\d+\.\d+\.\d+(-(alpha|beta|rc)([.-]?\d+)?)?$') {
    throw "VERSION 不合法：$version（期望 0.1.1 / 0.1.1-rc1 / 0.1.1-beta.2 这类语义化版本）"
}

# Catch a broken backend before it becomes a release zip (a mis-indented commit
# once reached HEAD; verify-release only runs after packaging).
# host 与验收机的 Python 版本不同：显式 -Python 优先，否则回落常见安装路径
if (-not (Test-Path $Python)) {
    foreach ($cand in @('C:\Program Files\Python312\python.exe', 'C:\Program Files\Python314\python.exe')) {
        if (Test-Path $cand) { $Python = $cand; break }
    }
}
if (-not (Test-Path $Python)) { throw "找不到 Python，请用 -Python 指定解释器路径" }
$pyFiles = @(Get-ChildItem (Join-Path $SourceRoot 'backend') -Filter '*.py' -Recurse -File |
    Where-Object { $_.FullName -notmatch '\\vendor\\' })
foreach ($file in $pyFiles) {
    & $Python -c "import sys; compile(open(sys.argv[1], encoding='utf-8').read(), sys.argv[1], 'exec')" $file.FullName
    if ($LASTEXITCODE -ne 0) { throw "后端语法错误，拒绝打包：$($file.FullName)" }
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$stage = Join-Path $env:TEMP ("vsadmin-release-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $stage | Out-Null
$payload = Join-Path $stage 'vsadmin'
New-Item -ItemType Directory -Force -Path $payload | Out-Null

function Copy-Tree([string]$From, [string]$To, [string[]]$ExcludeDirs = @()) {
    if (-not (Test-Path $From)) { throw "missing source: $From" }
    New-Item -ItemType Directory -Force -Path $To | Out-Null
    Get-ChildItem $From -Force | ForEach-Object {
        if ($_.PSIsContainer) {
            if ($ExcludeDirs -contains $_.Name) { return }
            Copy-Tree $_.FullName (Join-Path $To $_.Name) $ExcludeDirs
        } else {
            Copy-Item $_.FullName (Join-Path $To $_.Name) -Force
        }
    }
}

Copy-Tree (Join-Path $SourceRoot 'backend') (Join-Path $payload 'backend') @('__pycache__')
Copy-Tree (Join-Path $SourceRoot 'webui') (Join-Path $payload 'webui') @('walk')
Copy-Tree (Join-Path $SourceRoot 'htdocs') (Join-Path $payload 'htdocs') @()
Copy-Tree (Join-Path $SourceRoot 'tests') (Join-Path $payload 'tests') @('__pycache__', 'walk')
Copy-Tree (Join-Path $SourceRoot 'deploy') (Join-Path $payload 'deploy') @()
# rc23：提交前置拦截的 guard 从安装包内 tools 读取（MinGit 不随包）
Copy-Tree (Join-Path $SourceRoot 'tools') (Join-Path $payload 'tools') @('MinGit', '__pycache__')
New-Item -ItemType Directory -Force -Path (Join-Path $payload 'docs') | Out-Null
foreach ($name in @('version-manifest.md', 'cutover-checklist.md', 'cutover-waivers.example.json', '生产部署方案.md', '交付说明.md', 'release-artifact.md', 'v1-production-cutover.md')) {
    $source = Join-Path $SourceRoot ('docs\' + $name)
    if (Test-Path $source) { Copy-Item $source (Join-Path $payload ('docs\' + $name)) -Force }
}
Copy-Item (Join-Path $SourceRoot 'README.md') (Join-Path $payload 'README.md') -Force
Copy-Item (Join-Path $SourceRoot 'VERSION') (Join-Path $payload 'VERSION') -Force

$fileCount = (Get-ChildItem $payload -Recurse -File).Count
$sizeBytes = (Get-ChildItem $payload -Recurse -File | Measure-Object Length -Sum).Sum
$release = [ordered]@{
    version = $version
    generated_at = (Get-Date).ToString('o')
    git_commit = $short
    source_root = $SourceRoot
    file_count = $fileCount
    payload_bytes = $sizeBytes
    note = 'Contains backend/webui/deploy/docs only; no admin.db, backups, tokens or secrets.'
    manifest_sha256 = ''
}
$manifestPath = Join-Path $payload 'docs\version-manifest.md'
if (Test-Path $manifestPath) {
    $release.manifest_sha256 = (Get-FileHash -Algorithm SHA256 $manifestPath).Hash.ToLower()
}
$jsonPath = Join-Path $OutDir ("RELEASE-$version.json")
$release | ConvertTo-Json -Depth 4 | Set-Content -Path $jsonPath -Encoding UTF8

$zip = Join-Path $OutDir ("vsadmin-$version.zip")
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path (Join-Path $stage 'vsadmin') -DestinationPath $zip -CompressionLevel Optimal
$hash = (Get-FileHash -Algorithm SHA256 $zip).Hash.ToLower()
"$hash  $(Split-Path $zip -Leaf)" | Set-Content -Path ($zip + '.sha256') -Encoding ASCII
Remove-Item $stage -Recurse -Force -ErrorAction SilentlyContinue
Write-Host ("[+] release packaged: {0}  (version {1}, commit {2})" -f $zip, $version, $short)
Write-Host ("    sha256: {0}" -f $hash)
Write-Host ("    files: {0}, payload: {1:N1} MB, report: {2}" -f $fileCount, ($sizeBytes / 1MB), $jsonPath)
