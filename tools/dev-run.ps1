# Start the console from source in direct mode (no Apache, no admin rights).
# Repository root, data dir and Subversion tools can be overridden with parameters
# or environment variables; defaults create a throw-away demo layout under %TEMP%.
[CmdletBinding()]
param(
    [string]$ReposRoot = $env:VSVSN_REPOS_ROOT,
    [string]$DataDir = $env:VSVSN_ADMIN_DATA,
    [string]$TemplateDirs = $env:VSVSN_TEMPLATE_DIRS,
    [string]$Python = 'python',
    [int]$Port = 8100
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$demo = Join-Path $env:TEMP 'vsadmin-demo'

if (-not $ReposRoot) { $ReposRoot = Join-Path $demo 'repos' }
if (-not $DataDir) { $DataDir = Join-Path $demo 'data' }
foreach ($dir in $ReposRoot, $DataDir) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
}

$env:VSVSN_ADMIN_DATA = $DataDir
$env:VSVSN_REPOS_ROOT = $ReposRoot
$env:VSVSN_TEMPLATE_DIRS = $TemplateDirs
$env:VSVSN_ADMIN_HOST = '127.0.0.1'
$env:VSVSN_ADMIN_PORT = "$Port"
$env:VSVSN_DIRECT_MODE = '1'
$env:VSVSN_INDEX_INTERVAL = '60'

Write-Host "console : http://127.0.0.1:$Port/" -ForegroundColor Cyan
Write-Host "repos   : $ReposRoot" -ForegroundColor DarkGray
Write-Host "data    : $DataDir" -ForegroundColor DarkGray
Write-Host "首次启动会创建 admin.db；登录账号见 $DataDir\bootstrap.json（缺省 admin）。" -ForegroundColor DarkGray

Push-Location $repo
try { & $Python 'backend\run.py' } finally { Pop-Location }
