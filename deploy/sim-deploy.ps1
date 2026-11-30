# 模拟生产环境部署：把源码快照部署到 C:\vsadmin-stage，并重启 sim_production（8210/8211）。
# 用途：每轮迭代都先走一遍“打包产物 → 模拟生产 → sim 24 项验收”，避免只测源码。
#
# 用法（管理员或普通会话均可，无需安装）：
#   powershell -ExecutionPolicy Bypass -File C:\vsadmin\deploy\sim-deploy.ps1
#   powershell -ExecutionPolicy Bypass -File C:\vsadmin\deploy\sim-deploy.ps1 -NoStart
param(
  [string]$Source = "C:\vsadmin",
  [string]$StageRoot = "C:\vsadmin-stage\vsadmin",
  [int]$Port = 8210,
  [int]$Upstream = 8211,
  [string]$User = "admin",
  [string]$Password = "CHANGE_ME",
  [switch]$NoStart
)
$ErrorActionPreference = "Stop"

function Stop-SimProcesses {
  Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.CommandLine -match 'sim_production\.py|vsadmin-sim\\app\\backend\\run\.py' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Start-Sleep -Milliseconds 800
}

if (-not (Test-Path $Source)) { throw "源码目录不存在：$Source" }
$python = (Get-Command python.exe -ErrorAction SilentlyContinue).Source
if (-not $python) { $python = "C:\Program Files\Python312\python.exe" }
if (-not (Test-Path $python)) { throw "找不到 python.exe" }

Stop-SimProcesses

Write-Host "[1/4] 清理旧 staging：$StageRoot"
if (Test-Path $StageRoot) { Remove-Item $StageRoot -Recurse -Force }
New-Item -ItemType Directory -Path $StageRoot -Force | Out-Null

Write-Host "[2/4] 复制源码快照（backend/webui/htdocs/deploy/tests/VERSION）"
foreach ($dir in @("backend", "webui", "htdocs", "deploy", "tests")) {
  $src = Join-Path $Source $dir
  if (Test-Path $src) {
    & robocopy $src (Join-Path $StageRoot $dir) /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
  }
}
foreach ($file in @("VERSION", "README.md", "LICENSE")) {
  $src = Join-Path $Source $file
  if (Test-Path $src) { Copy-Item $src (Join-Path $StageRoot $file) -Force }
}
$version = if (Test-Path (Join-Path $StageRoot "VERSION")) { (Get-Content (Join-Path $StageRoot "VERSION") -Raw).Trim() } else { "unknown" }
$count = (Get-ChildItem $StageRoot -Recurse -File).Count
Write-Host "      staging VERSION=$version, files=$count"

if ($NoStart) { Write-Host "已跳过启动（-NoStart）"; return }

Write-Host "[3/4] 启动 sim_production（port=$Port, upstream=$Upstream）"
$logRoot = Split-Path $StageRoot -Parent
if (-not (Test-Path $logRoot)) { New-Item -ItemType Directory -Path $logRoot -Force | Out-Null }
$outLog = Join-Path $logRoot "sim-out.log"
$errLog = Join-Path $logRoot "sim-err.log"
Start-Process -FilePath $python -WorkingDirectory $Source -WindowStyle Hidden `
  -ArgumentList @("tests\sim_production.py", "--package", $StageRoot, "--port", "$Port", "--upstream", "$Upstream") `
  -RedirectStandardOutput $outLog -RedirectStandardError $errLog | Out-Null

Write-Host "[4/4] 等待模拟生产就绪…"
$auth = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes("${User}:${Password}"))
$base = "http://127.0.0.1:$Port/!/api/health"
$ok = $false
for ($i = 0; $i -lt 60; $i++) {
  Start-Sleep -Milliseconds 500
  try {
    $resp = Invoke-WebRequest -Uri $base -Headers @{ Authorization = "Basic $auth" } -UseBasicParsing -TimeoutSec 3
    if ($resp.StatusCode -eq 200) { $ok = $true; break }
  } catch { }
}
if (-not $ok) {
  Write-Host "模拟生产启动失败，日志：$outLog / $errLog" -ForegroundColor Red
  exit 2
}
Write-Host "OK 模拟生产已就绪：http://127.0.0.1:$Port/!/  （package VERSION=$version）" -ForegroundColor Green
Write-Host "下一步：python C:\vsadmin\tests\sim_prod_smoke.py"