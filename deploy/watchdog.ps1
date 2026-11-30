# Watchdog: restarts the console when it stops answering, and logs to the
# Windows event log. Two consecutive failures are required so one slow request
# cannot kill a healthy console; a stray process holding the port is stopped.
[CmdletBinding()]
param(
    [int]$Port = 8099,
    [string]$TaskName = 'VisualSVN Admin Console',
    [int]$TimeoutSec = 15,
    [int]$Failures = 3,
    [switch]$Loop,
    [int]$LoopSeconds = 10
)

$ErrorActionPreference = 'Continue'
$stateFile = 'C:\ProgramData\VisualSVN Server\admin\watchdog-state.txt'
$watchdogLog = Join-Path (Split-Path $stateFile) 'watchdog.log'

function Write-WatchdogLog([string]$Message) {
    try {
        Add-Content -Path $watchdogLog -Encoding UTF8 -Value ("{0} {1}" -f (Get-Date -Format 'o'), $Message)
    } catch {
        # logging must never break the supervisor
    }
}

# 单实例：重复安装/手工再次启动会各起一个 -Loop，多个门狗互相抢着重启控制台，
# 造成 Apache 503 重启风暴（2026-11-24 实测同一秒出现 2/3/4/9/12/13/20/23 次计数）。
# 抢不到互斥量的实例直接退出，只留第一个。
$watchdogMutex = New-Object System.Threading.Mutex($false, 'Global\VSVSN_AdminConsole_Watchdog')
if (-not $watchdogMutex.WaitOne(0)) {
    exit 0
}

function Send-Alert([string]$Message, [int]$EventId = 4101) {
    $notify = Join-Path $PSScriptRoot 'notify.ps1'
    if (Test-Path $notify) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $notify -Message $Message -Level danger -EventId $EventId -Target 'watchdog' | Out-Null
    } else {
        Write-EventLog -LogName Application -Source 'VisualSVN Admin Console' -EventId $EventId -EntryType Warning -Message $Message -ErrorAction SilentlyContinue
    }
}



function Test-Console {
    $code = (& curl.exe -s -o NUL -w '%{http_code}' --max-time $TimeoutSec --noproxy '*' "http://127.0.0.1:$Port/admin/api/health") 2>$null
    return ("$code".Trim() -eq '200')
}

$restartHistory = @()

if ($Loop) {
    # Long-running supervisor: Task Scheduler cannot repeat faster than once a
    # minute, so the watchdog task runs at startup and checks every $LoopSeconds.
    while ($true) {
        try {
            if (Test-Console) {
                Remove-Item $stateFile -Force -ErrorAction SilentlyContinue
            } else {
                $loopCount = 0
                if (Test-Path $stateFile) { $loopCount = [int](Get-Content $stateFile -ErrorAction SilentlyContinue) }
                $loopCount = $loopCount + 1
                $loopCount | Set-Content -Path $stateFile -Encoding ascii
                if ($loopCount -ge $Failures) {
                    $message = "VisualSVN Admin Console health check failed $loopCount times; restarting."
                    Write-WatchdogLog $message
                    Send-Alert $message 4101
                    Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | ForEach-Object {
                        Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue
                    }
                    Start-Sleep -Seconds 2
                    try {
                        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
                        Start-Sleep -Seconds 1
                        Start-ScheduledTask -TaskName $TaskName
                    } catch {
                        Send-Alert "$message $($_.Exception.Message)" 4101
                    }
                    $restartHistory = @($restartHistory | Where-Object { (Get-Date) - $_ -lt (New-TimeSpan -Minutes 10) })
                    $restartHistory += Get-Date
                    if ($restartHistory.Count -ge 3) {
                        Write-WatchdogLog "restart storm detected ($($restartHistory.Count) restarts / 10min); backoff 120s"
                        Start-Sleep -Seconds 120
                    }
                    # 给控制台启动留出宽限期，避免“刚启动还没 bind 就被下一轮判定失败再杀”
                    Start-Sleep -Seconds 45
                    Remove-Item $stateFile -Force -ErrorAction SilentlyContinue
                }
            }
        } catch {
            # never let a transient error kill the supervisor
        }
        Start-Sleep -Seconds $LoopSeconds
    }
}

$code = (& curl.exe -s -o NUL -w '%{http_code}' --max-time $TimeoutSec --noproxy '*' "http://127.0.0.1:$Port/admin/api/health") 2>$null
$alive = ("$code".Trim() -eq '200')

if ($alive) {
    Remove-Item $stateFile -Force -ErrorAction SilentlyContinue
    exit 0
}

$count = 0
if (Test-Path $stateFile) { $count = [int](Get-Content $stateFile -ErrorAction SilentlyContinue) }
$count = $count + 1
$count | Set-Content -Path $stateFile -Encoding ascii
if ($count -lt $Failures) { exit 0 }

$message = "VisualSVN Admin Console health check failed $count times; restarting."
Write-WatchdogLog $message
Send-Alert $message 4101

# stop a leftover process that still owns the port, otherwise the new instance
# cannot bind and the loop restarts forever
Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | ForEach-Object {
    Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 2
try {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Start-Sleep -Seconds 1
    Start-ScheduledTask -TaskName $TaskName
} catch {
    Send-Alert "$message $($_.Exception.Message)" 4101
}
Remove-Item $stateFile -Force -ErrorAction SilentlyContinue
