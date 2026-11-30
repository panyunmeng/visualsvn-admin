# VisualSVN Admin Console - unified alert notifier
#
# Event IDs (Application log, source "VisualSVN Admin Console"):
#   4100 backup failure | 4101 watchdog restart | 4102 drill failure | 4103 capacity alert
#
# Usage:
#   .\notify.ps1 -Message "备份失败: repo=xxx" -Level danger -EventId 4100 -Target "policy:abc"
#
# Dedupe: key = (EventId, Target or message hash), window 30 min by default,
# state persisted in admin\notify-state.json so restarts do not resend.
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Message,
    [ValidateSet('info', 'warn', 'danger')][string]$Level = 'warn',
    [int]$EventId = 4100,
    [string]$Target = '',
    [int]$DedupeMinutes = 30,
    [string]$WebhookUrl = ''
)

$ErrorActionPreference = 'Continue'
$dataDir = Join-Path $env:ProgramData 'VisualSVN Server\admin'
$statePath = Join-Path $dataDir 'notify-state.json'
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$webhookFile = Join-Path $dataDir 'notify-webhook.txt'
if (-not $WebhookUrl -and (Test-Path $webhookFile)) {
    try { $WebhookUrl = (Get-Content $webhookFile -Raw -ErrorAction Stop).Trim() } catch { }
}
if (-not $WebhookUrl -and $env:VSVSN_WEBHOOK_URL) { $WebhookUrl = $env:VSVSN_WEBHOOK_URL }

$sha = [System.Security.Cryptography.SHA256]::Create()
if (-not $Target) {
    $Target = ([System.BitConverter]::ToString(
        $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($Message))) -replace '-', '').Substring(0, 24)
}
$key = "$EventId|$Target"
$state = @{}
if (Test-Path $statePath) {
    try {
        $parsed = Get-Content $statePath -Raw | ConvertFrom-Json
        if ($parsed) {
            foreach ($property in $parsed.PSObject.Properties) {
                $state[$property.Name] = $property.Value
            }
        }
    } catch { $state = @{} }
}
$now = Get-Date
if ($state.ContainsKey($key) -and $state[$key].last) {
    try {
        $last = [datetime]::Parse($state[$key].last)
        if (($now - $last).TotalMinutes -lt $DedupeMinutes) {
            $state[$key].suppressed = [int]$state[$key].suppressed + 1
            ($state | ConvertTo-Json -Depth 5) | Set-Content -Path $statePath -Encoding UTF8
            Write-Host "[i] duplicate alert suppressed ($([int]($now - $last).TotalMinutes) min): $Message"
            exit 0
        }
    } catch { }
}

$source = 'VisualSVN Admin Console'
$exit = 0
try {
    if (-not [System.Diagnostics.EventLog]::SourceExists($source)) {
        New-EventLog -LogName Application -Source $source -ErrorAction Stop
    }
    $entryType = switch ($Level) {
        'danger' { [System.Diagnostics.EventLogEntryType]::Error }
        'warn' { [System.Diagnostics.EventLogEntryType]::Warning }
        default { [System.Diagnostics.EventLogEntryType]::Information }
    }
    Write-EventLog -LogName Application -Source $source -EventId $EventId -EntryType $entryType -Message $Message
    Write-Host "[+] event log $EventId ($Level): $Message"
} catch {
    $exit = 1
    Write-Warning "event log write failed: $($_.Exception.Message)"
}

if ($WebhookUrl) {
    $content = "[$Level][$EventId] $Message"
    $webhookHost = ''
    try { $webhookHost = ([uri]$WebhookUrl).Host.ToLower() } catch { }
    if ($webhookHost -like '*qyapi.weixin.qq.com') {
        $payload = @{ msgtype = 'text'; text = @{ content = $content } } | ConvertTo-Json -Depth 4
    } elseif ($webhookHost -like '*open.feishu.cn') {
        $payload = @{ msg_type = 'text'; content = @{ text = $content } } | ConvertTo-Json -Depth 4
    } elseif ($webhookHost -like '*hooks.slack.com') {
        $payload = @{ text = $content } | ConvertTo-Json -Depth 4
    } else {
        $payload = @{ text = $content } | ConvertTo-Json -Depth 4
    }
    $sent = $false
    for ($attempt = 1; $attempt -le 2; $attempt++) {
        try {
            Invoke-RestMethod -Uri $WebhookUrl -Method Post -ContentType 'application/json; charset=utf-8' -Body $payload -TimeoutSec 10 | Out-Null
            $sent = $true
            break
        } catch {
            if ($attempt -eq 2) { Write-Warning "webhook failed: $($_.Exception.Message)" }
            else { Start-Sleep -Seconds 2 }
        }
    }
    if ($sent) { Write-Host '[+] webhook delivered' } else { $exit = 1 }
}

$state[$key] = @{ last = $now.ToString('o'); suppressed = 0 }
try {
    ($state | ConvertTo-Json -Depth 5) | Set-Content -Path $statePath -Encoding UTF8
} catch { }
exit $exit
