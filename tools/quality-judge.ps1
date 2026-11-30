# 提交日志质量判定 worker 的薄封装。判定逻辑在 backend/quality_worker.py。
#
# 例：
#   pwsh -File tools\quality-judge.ps1 -Limit 50                    # 默认 rules，零依赖
#   pwsh -File tools\quality-judge.ps1 -Backend llm -BaseUrl https://api.siliconflow.cn/v1 `
#        -Model Qwen/Qwen3-8B -Redact                                # 云端 + 脱敏
#
# 生产由安装器注册的计划任务每 10 分钟调用一次本脚本，参数：
#   -Backend rules -Limit 100 -ConsoleUrl http://127.0.0.1:8099
#   -DataDir <数据目录> -Python <python.exe> -LogPath <数据目录>\logs\quality-judge.log
# -DataDir 会写入 VSVSN_ADMIN_DATA，worker 才能从数据目录读到 quality-worker-token.txt。
#
# 密钥：优先 -ApiKey，其次环境变量 VSVSN_QUALITY_LLM_API_KEY / QUALITY_LLM_API_KEY /
# SILICONFLOW_API_KEY。密钥不写入任何文件、日志或 admin.db。
# worker token：-WorkerToken > VSVSN_QUALITY_WORKER_TOKEN > <数据目录>\quality-worker-token.txt。
[CmdletBinding()]
param(
    [ValidateSet('', 'rules', 'classifier', 'llm')]
    [string]$Backend = '',
    [string]$ConsoleUrl = 'http://127.0.0.1:8099',
    [string]$User = 'admin',
    [string]$WorkerToken = '',
    [string]$BaseUrl = '',
    [string]$Model = '',
    [string]$ApiKey = '',
    [string]$ClassifierPath = '',
    [string]$Config = '',
    [int]$Limit = 50,
    [string]$Since = '',
    [switch]$DryRun,
    [switch]$Redact,
    [double]$Timeout = 25,
    [double]$BudgetSeconds = 1800,
    [int]$Concurrency = 1,
    [string]$DataDir = '',
    [string]$Python = '',
    [string]$LogPath = ''
)

$ErrorActionPreference = 'Stop'
# 计划任务运行在 SYSTEM 下：任务计划缓存的环境可能是旧数据目录，显式 -DataDir 优先。
if ($DataDir) { $env:VSVSN_ADMIN_DATA = $DataDir }
# Windows PowerShell 5.1 用控制台代码页解码原生进程输出（中文系统是 936），而 Python
# 输出会按 locale 编码；两边不改就会把“完成/judged_ok”写成乱码日志。统一成 UTF-8。
$env:PYTHONIOENCODING = 'utf-8'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$repo = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$python = if ($Python) { $Python } elseif ($env:VSVSN_PYTHON) { $env:VSVSN_PYTHON } else { 'python' }
$worker = Join-Path (Join-Path $repo 'backend') 'quality_worker.py'
if (-not (Test-Path -LiteralPath $worker)) {
    Write-Error "找不到 worker：$worker"
    exit 2
}

$workerArgs = @(
    $worker,
    '--console-url', $ConsoleUrl,
    '--user', $User,
    '--limit', "$Limit",
    '--timeout', "$Timeout",
    '--budget-seconds', "$BudgetSeconds",
    '--concurrency', "$Concurrency"
)
if ($Backend) { $workerArgs += @('--backend', $Backend) }
if ($WorkerToken) { $workerArgs += @('--worker-token', $WorkerToken) }
if ($BaseUrl) { $workerArgs += @('--base-url', $BaseUrl) }
if ($Model) { $workerArgs += @('--model', $Model) }
if ($ApiKey) { $workerArgs += @('--api-key', $ApiKey) }
if ($ClassifierPath) { $workerArgs += @('--classifier-path', $ClassifierPath) }
if ($Config) { $workerArgs += @('--config', $Config) }
if ($Since) { $workerArgs += @('--since', $Since) }
if ($DryRun) { $workerArgs += '--dry-run' }
if ($Redact) { $workerArgs += '--redact' }

$logLines = New-Object System.Collections.Generic.List[string]
$startedAt = Get-Date
$exitCode = 0
try {
    & $python @workerArgs 2>&1 | ForEach-Object {
        $line = [string]$_
        Write-Host $line
        $logLines.Add($line)
    }
    $exitCode = $LASTEXITCODE
} catch {
    $message = "worker 启动失败：$($_.Exception.Message)"
    Write-Host $message -ForegroundColor Red
    $logLines.Add($message)
    $exitCode = 2
}

if ($LogPath) {
    try {
        $logDir = Split-Path -Parent $LogPath
        if ($logDir -and -not (Test-Path -LiteralPath $logDir)) {
            New-Item -ItemType Directory -Force -Path $logDir | Out-Null
        }
        # 每 10 分钟一次、长期运行：只保留最近约 5 MB，避免日志无限增长。
        if (Test-Path -LiteralPath $LogPath) {
            $size = (Get-Item -LiteralPath $LogPath).Length
            if ($size -gt 5MB) {
                Move-Item -LiteralPath $LogPath -Destination ($LogPath + '.old') -Force
            }
        }
        $stamp = $startedAt.ToString('yyyy-MM-dd HH:mm:ss')
        $header = "[$stamp] backend=$(if ($Backend) { $Backend } else { 'config/rules' }) limit=$Limit exit=$exitCode" + "`r`n"
        [System.IO.File]::AppendAllText($LogPath, $header + (($logLines | ForEach-Object { $_ }) -join "`r`n") + "`r`n",
            (New-Object System.Text.UTF8Encoding($false)))
    } catch {
        Write-Warning "写 worker 日志失败：$($_.Exception.Message)"
    }
}
exit $exitCode
