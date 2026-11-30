# Site probe: independent liveness check for Apache and the admin console.
# Complements watchdog.ps1 (which only probes the console port 8099):
#   - GET /admin/     must return 200 (console login shell through Apache)
#   - GET /svn/       must return 401/200/403 (Apache/VisualSVN alive and answering)
# Run by scheduled task at startup in -Loop mode; also usable from another host:
#   .\site-probe.ps1 -BaseUrl https://svn.example.com -Loop
[CmdletBinding()]
param(
    [string]$BaseUrl = 'http://127.0.0.1',
    [int]$LoopSeconds = 60,
    [int]$Failures = 2,
    [switch]$Loop,
    [int]$EventId = 4104
)

$ErrorActionPreference = 'Continue'
$stateDir = 'C:\ProgramData\VisualSVN Server\admin'
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
$stateFile = Join-Path $stateDir 'site-probe-state.txt'
$notify = Join-Path $PSScriptRoot 'notify.ps1'

function Probe-Url([string]$Url, [int[]]$Accept) {
    $code = (& curl.exe -s -o NUL -w '%{http_code}' --max-time 10 --noproxy '*' $Url) 2>$null
    $status = "$code".Trim()
    if ($status -eq '000' -or -not $status) { return @{ ok = $false; status = '000' } }
    $value = 0
    [void][int]::TryParse($status, [ref]$value)
    return @{ ok = ($Accept -contains $value); status = $status }
}

function Send-ProbeAlert([string]$Message) {
    if (Test-Path $notify) {
        & powershell.exe -NoProfile -ExecutionPolicy Bypass -File $notify `
            -Message $Message -Level danger -EventId $EventId -Target 'site-probe' | Out-Null
    } else {
        Write-EventLog -LogName Application -Source 'VisualSVN Admin Console' `
            -EventId $EventId -EntryType Error -Message $Message -ErrorAction SilentlyContinue
    }
}

function Invoke-SiteCheck {
    $admin = Probe-Url "$BaseUrl/admin/" @(200, 302)
    $prefix = [Environment]::GetEnvironmentVariable('VSVSN_REPO_URL_PREFIX', 'Machine')
    if ($null -eq $prefix) { $prefix = '/svn' }
    $prefix = ([string]$prefix).TrimEnd('/')
    $svnUrl = if ($prefix) { "$BaseUrl$prefix/" } else { "$BaseUrl/" }
    $svnAccept = if ($prefix) { @(200, 401, 403) } else { @(200, 302, 401, 403) }
    $svn = Probe-Url $svnUrl $svnAccept
    if ($admin.ok -and $svn.ok) {
        Remove-Item $stateFile -Force -ErrorAction SilentlyContinue
        return $true
    }
    $count = 0
    if (Test-Path $stateFile) { $count = [int](Get-Content $stateFile -ErrorAction SilentlyContinue) }
    $count = $count + 1
    $count | Set-Content -Path $stateFile -Encoding ascii
    if ($count -ge $Failures) {
        Send-ProbeAlert ("站点不可用：$BaseUrl admin=" + $admin.status + " svn=" + $svn.status +
                         "（连续 $count 次探测失败）")
        Remove-Item $stateFile -Force -ErrorAction SilentlyContinue
    }
    return $false
}

if ($Loop) {
    while ($true) {
        try { [void](Invoke-SiteCheck) } catch { }
        Start-Sleep -Seconds $LoopSeconds
    }
} else {
    $ok = Invoke-SiteCheck
    if ($ok) { Write-Host "[+] site probe ok: $BaseUrl"; exit 0 }
    Write-Host "[!] site probe failed: $BaseUrl"
    exit 0
}
