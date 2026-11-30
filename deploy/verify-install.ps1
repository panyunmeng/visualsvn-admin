# Post-install verification: catch the differences between the lab and
# production *on production* (D: data dir, wrapper env, Apache token, Basic).
#
# Usage (admin PowerShell):
#   .\verify-install.ps1 -DataDir "D:\VSAdminData" -User admin
#   # add -Password '...' to also test the Apache Basic path
#   # -SkipHttp skips HTTP checks (e.g. console intentionally stopped)
[CmdletBinding()]
param(
    [string]$InstallRoot = 'C:\ProgramData\VisualSVN Server\vsadmin',
    [string]$DataDir = 'D:\VSAdminData',
    [string]$Conf = 'C:\Program Files\VisualSVN Server\conf\httpd-custom.conf',
    [string]$WebUI = 'C:\Program Files\VisualSVN Server\WebUI',
    [string]$Python = 'C:\Program Files\Python312\python.exe',
    [int]$Port = 8099,
    [string]$User = '',
    [string]$Password = '',
    [switch]$SkipHttp
)

$ErrorActionPreference = 'Stop'
$fail = 0
$warn = 0

function Check([string]$name, [bool]$ok, [string]$detail = '') {
    if ($ok) {
        Write-Host "[PASS] $name" -ForegroundColor Green
    } else {
        Write-Host "[FAIL] $name $detail" -ForegroundColor Red
        $script:fail++
    }
}

function Warn([string]$name, [string]$detail = '') {
    Write-Host "[WARN] $name $detail" -ForegroundColor Yellow
    $script:warn++
}

Write-Host "== console install verify ==" -ForegroundColor Cyan
Write-Host "  InstallRoot=$InstallRoot"
Write-Host "  DataDir=$DataDir"
Write-Host "  Conf=$Conf"
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { Warn '当前不是管理员：token/Apache/数据库检查可能因 ACL 无法读取，建议管理员运行' }

# 1. wrapper must set env on one line (a split `set "VAR=` silently falls back to C:)
$wrapper = Join-Path $InstallRoot 'run-console.cmd'
Check 'wrapper 存在' (Test-Path $wrapper) $wrapper
if (Test-Path $wrapper) {
    $lines = @(Get-Content $wrapper)
    $bad = @($lines | Where-Object { $_ -match '^set "' -and $_ -notmatch '^set "[^"]+"$' })
    Check 'wrapper 的 set 行不跨行' ($bad.Count -eq 0) ($bad -join ' | ')
    $dataLine = @($lines | Where-Object { $_ -match 'VSVSN_ADMIN_DATA=' })
    $dataVal = if ($dataLine.Count -and $dataLine[0] -match 'VSVSN_ADMIN_DATA=(.*)"') { $Matches[1].Trim() } else { '' }
    Check 'wrapper 指向的数据目录正确' ($dataVal -eq $DataDir) "wrapper=$dataVal expected=$DataDir"
}

# 2. Apache token must equal the console token file (otherwise every API call is 401)
$tokenPath = Join-Path $DataDir 'console-token.txt'
$token = ''
try {
    if ([IO.File]::Exists($tokenPath)) {
        $token = [IO.File]::ReadAllText($tokenPath, [Text.Encoding]::UTF8).Trim([char]0xFEFF, ' ', "`t", "`r", "`n")
    }
} catch { Warn "无法读取 console token（需要管理员）：$($_.Exception.Message)" }
if ($token) { Check 'console token 文件存在' $true $tokenPath }
else { Warn '跳过 token 检查（文件不可读或不存在）' $tokenPath }
$cfgToken = ''
$cfgText = ''
try {
    if ([IO.File]::Exists($Conf)) {
        $cfgText = [IO.File]::ReadAllText($Conf, [Text.Encoding]::UTF8)
        if ($cfgText -match 'X-Console-Token\s+"([^"]+)"') { $cfgToken = $Matches[1] }
    }
} catch { Warn "无法读取 httpd-custom.conf（需要管理员）：$($_.Exception.Message)" }
if ($cfgToken) { Check 'httpd-custom.conf 含 X-Console-Token' $true $Conf }
else { Warn '跳过 X-Console-Token 检查（配置不可读或缺失）' $Conf }
if ($token -and $cfgToken) {
    Check 'Apache 与 console token 一致' ($token -eq $cfgToken) '（值不同，需重跑安装器或同步 token）'
}
if ($cfgText) {
    Check 'httpd-custom.conf 注入 X-Remote-User' ($cfgText -match 'RequestHeader\s+set\s+X-Remote-User') ''
    Check 'Apache 代理 /!/api' ($cfgText -match 'ProxyPass\s+/!/api') ''
} else {
    Warn '跳过 Apache 反代检查（配置不可读，需要管理员）' $Conf
}

# 3. NativeShell assets/config
$indexPath = Join-Path $WebUI 'index.html'
$cfgJs = Join-Path $WebUI 'static\config.js'
Check 'WebUI index.html 存在' (Test-Path $indexPath) $indexPath
Check 'WebUI static/config.js 存在' (Test-Path $cfgJs) $cfgJs
if ((Test-Path $indexPath) -and (Test-Path $cfgJs)) {
    $idx = [IO.File]::ReadAllText($indexPath, [Text.Encoding]::UTF8)
    $js = [IO.File]::ReadAllText($cfgJs, [Text.Encoding]::UTF8)
    Check 'index.html 引用 /!/static/config.js' ($idx -match '/!/static/config\.js') ''
    Check 'config.js 使用 /!/api + hash 模式' ($js -match '/!/api' -and $js -match 'HASH_MODE__=true') $js
}

# 4. database preserved
$db = Join-Path $DataDir 'admin.db'
try {
    if ($isAdmin) {
        Check 'admin.db 存在' ([IO.File]::Exists($db)) $db
    } else {
        Warn '跳过 admin.db 检查（数据目录 ACL 仅 SYSTEM/Administrators）' $db
    }
    if ($isAdmin -and [IO.File]::Exists($db) -and (Test-Path $Python)) {
        $counts = & $Python -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); print('admins=%d audit=%d' % (c.execute('select count(*) from admins').fetchone()[0], c.execute('select count(*) from audit').fetchone()[0]))" $db
        Check "数据库可读（$counts）" ($LASTEXITCODE -eq 0) "$counts"
    }
} catch { Warn "无法读取 admin.db（需要管理员）：$($_.Exception.Message)" }

# 5. console health + direct API with token (proves token/header wiring)
if (-not $SkipHttp) {
    $healthOk = $false
    $lastHealth = ''
    for ($i = 0; $i -lt 25; $i++) {
        try {
            $health = Invoke-WebRequest -UseBasicParsing -TimeoutSec 4 "http://127.0.0.1:$Port/admin/api/health"
            if ($health.StatusCode -eq 200) { $healthOk = $true; break }
            $lastHealth = "HTTP $($health.StatusCode)"
        } catch { $lastHealth = "$_" }
        Start-Sleep -Seconds 1
    }
    Check 'console 127.0.0.1:8099 健康' $healthOk $lastHealth

    if ($token) {
        $who = if ($User) { $User } else { '' }
        if (-not $who -and (Test-Path $Python) -and (Test-Path $db)) {
            $who = (& $Python -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); r=c.execute(\"select username from admins where role='superadmin' limit 1\").fetchone(); print(r[0] if r else '')" $db | Out-String).Trim()
        }
        if (-not $who) { Warn '跳过直连 /me：没有可用的用户名' }
        else {
            try {
                $resp = Invoke-WebRequest -UseBasicParsing -TimeoutSec 8 -Headers @{
                    'X-Console-Token' = $token
                    'X-Remote-User' = $who
                } "http://127.0.0.1:$Port/admin/api/me"
                Check "直连 /me（$who）" ($resp.StatusCode -eq 200) $resp.StatusCode
            } catch { Check "直连 /me（$who）" $false "$_" }
        }
    }

    # 6. Apache + Basic path (only if a password is supplied; never prompt)
    if ($User -and $Password) {
        $code = & curl.exe -s -o NUL -w "%{http_code}" --max-time 10 -u "$($User):$($Password)" "http://127.0.0.1/!/api/me"
        Check "Apache + Basic /!/api/me（$User）" ("$code" -eq '200') "HTTP $code"
    } else {
        Warn '跳过 Apache + Basic 检查：传 -User 和 -Password 可验证最终登录链路'
    }
}

Write-Host ''
if ($fail -eq 0) {
    Write-Host "== verify: PASS (warnings=$warn) ==" -ForegroundColor Green
    exit 0
}
Write-Host "== verify: FAIL ($fail) ==" -ForegroundColor Red
exit 1
