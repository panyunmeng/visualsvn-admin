<#
.SYNOPSIS
    从生产 VisualSVN 导入账号（htpasswd）与分组（groups.conf）到当前控制台环境。

.DESCRIPTION
    1. 备份现有 htpasswd / groups.conf 到 admin-backup\import-<时间戳>；
    2. 复制生产文件（保持 CRLF、不写 BOM），并重置 ACL 为 VisualSVN 原厂模型；
    3. 检查“仓库 authz 引用的组是否都在 groups.conf 中”，列出缺失组；
    4. 验证给定样例仓库对该账号可 `svn ls`（可选）。

.EXAMPLE
    .\import-production.ps1 -Htpasswd 'D:\prod\htpasswd' -Groups 'D:\prod\groups.conf' `
        -SampleRepo '26218_DEM.GJ.GDJ206_SampleRailSaw1810EA' -SampleUser example-user
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Htpasswd,
    [Parameter(Mandatory = $true)][string]$Groups,
    [string]$ReposRoot = 'C:\Repositories',
    [string]$SampleRepo = '',
    [string]$SampleUser = '',
    [string]$SamplePass = ''
)
$ErrorActionPreference = 'Stop'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$backup = "C:\ProgramData\VisualSVN Server\admin-backup\import-$stamp"
New-Item -ItemType Directory -Force -Path $backup | Out-Null
foreach ($file in @('htpasswd', 'groups.conf')) {
    $current = Join-Path $ReposRoot $file
    if (Test-Path $current) { Copy-Item $current (Join-Path $backup $file) -Force }
    if (-not (Test-Path (Join-Path $backup $file))) { Copy-Item $current (Join-Path $backup ($file + '.missing')) -Force -ErrorAction SilentlyContinue }
}
if (-not (Test-Path $Htpasswd)) { throw "htpasswd 文件不存在：$Htpasswd" }
if (-not (Test-Path $Groups)) { throw "groups.conf 文件不存在：$Groups" }
Copy-Item $Htpasswd (Join-Path $ReposRoot 'htpasswd') -Force
Copy-Item $Groups (Join-Path $ReposRoot 'groups.conf') -Force
# VisualSVN 原厂 ACL：SYSTEM/Administrators 完全控制，NetworkService 读取
foreach ($file in @('htpasswd', 'groups.conf')) {
    $full = Join-Path $ReposRoot $file
    & icacls $full /inheritance:r | Out-Null
    & icacls $full /grant 'NT AUTHORITY\SYSTEM:(F)' 'BUILTIN\Administrators:(F)' 'NT AUTHORITY\NETWORK SERVICE:(R)' 'VisualSVN Server Admins:(R)' | Out-Null
}
Write-Host "[ok] 已导入 htpasswd 与 groups.conf（备份：$backup）"
Write-Host "[!] 控制台账号角色（超级管理员/管理员）仍保存在 admin.db；请在 用户管理 里核对角色与显示名。"

# 组引用完整性检查
$known = New-Object System.Collections.Generic.HashSet[string]
Get-Content (Join-Path $ReposRoot 'groups.conf') -Encoding utf8 | ForEach-Object {
    if ($_ -match '^\s*([^\s#\[][^=]*)=') { [void]$known.Add($Matches[1].Trim().ToLower()) }
}
$missing = @{}
Get-ChildItem $ReposRoot -Directory | ForEach-Object {
    $authz = Join-Path $_.FullName 'conf\VisualSVN-SvnAuthz.ini'
    if (-not (Test-Path $authz)) { return }
    Select-String -Path $authz -Pattern '@([A-Za-z0-9_.-]+)' -AllMatches | ForEach-Object {
        foreach ($m in $_.Matches) {
            $g = $m.Groups[1].Value.ToLower()
            if (-not $known.Contains($g)) { $missing[$g] = ($missing[$g] + 1) }
        }
    }
}
if ($missing.Count) {
    Write-Warn ("仓库 authz 引用的组不在 groups.conf 中：" + (($missing.GetEnumerator() | ForEach-Object { "@$($_.Key)($($_.Value))" }) -join ', '))
} else {
    Write-Host "[ok] 所有仓库 authz 引用的组都存在于 groups.conf"
}

if ($SampleRepo -and $SampleUser) {
    $prefix = [Environment]::GetEnvironmentVariable('VSVSN_REPO_URL_PREFIX', 'Machine')
    if ($null -eq $prefix) { $prefix = '/svn' }
    $prefix = ([string]$prefix).TrimEnd('/')
    $url = 'http://localhost' + $prefix + '/' + [uri]::EscapeDataString($SampleRepo)
    $svn = 'C:\Program Files\VisualSVN Server\bin\svn.exe'
    if ($SamplePass) {
        & $svn ls $url --username $SampleUser --password $SamplePass --non-interactive --no-auth-cache | Select-Object -First 3
    } else {
        & $svn ls $url --username $SampleUser --non-interactive --no-auth-cache | Select-Object -First 3
    }
    if ($LASTEXITCODE -ne 0) { throw "样例仓库验证失败：$SampleRepo / $SampleUser" }
    Write-Host "[ok] 样例访问验证通过：$SampleUser -> $SampleRepo"
}
Write-Host "[i] htpasswd/groups.conf 由 Apache 与 SVN 即时读取，无需重启 VisualSVN Server。"
