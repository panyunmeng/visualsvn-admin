<#
.SYNOPSIS
    VisualSVN 运维包装脚本（解决中文仓库名在命令行工具下报 E720003 的问题）。

.DESCRIPTION
    直接对 `C:\Repositories\26218_DEM...` 这类含中文的路径调用 svnlook/svnadmin
    在部分环境会失败；本脚本用临时 junction（ASCII 路径）指向仓库后再执行，完成后删除。

.EXAMPLE
    .\svn-op.ps1 -Repo '26218_DEM.GJ.GDJ206_SampleRailSaw1810EA' -Action verify
    .\svn-op.ps1 -Repo '26218_...' -Action youngest
    .\svn-op.ps1 -Repo '26218_...' -Action hotcopy -Destination 'D:\backup\repo1'
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Repo,
    [ValidateSet('verify', 'youngest', 'hotcopy')][string]$Action = 'verify',
    [string]$Destination = '',
    [string]$ReposRoot = 'C:\Repositories'
)
$ErrorActionPreference = 'Stop'
$VsBin = 'C:\Program Files\VisualSVN Server\bin'
$svnadmin = Join-Path $VsBin 'svnadmin.exe'
$svnlook = Join-Path $VsBin 'svnlook.exe'
$real = Join-Path $ReposRoot $Repo
if (-not (Test-Path $real)) { throw "仓库不存在：$real" }
$junction = Join-Path $env:TEMP ('svn-op-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
try {
    cmd /c mklink /J "$junction" "$real" | Out-Null
    if ($LASTEXITCODE -ne 0) { throw '创建 junction 失败' }
    switch ($Action) {
        'verify' {
            & $svnadmin verify --quiet "$junction"
            if ($LASTEXITCODE -ne 0) { throw "verify 失败（exit $LASTEXITCODE）" }
            Write-Host "[ok] verify $Repo"
        }
        'youngest' {
            & $svnlook youngest "$junction"
        }
        'hotcopy' {
            if (-not $Destination) { throw 'hotcopy 需要 -Destination' }
            & $svnadmin hotcopy "$junction" "$Destination"
            if ($LASTEXITCODE -ne 0) { throw "hotcopy 失败（exit $LASTEXITCODE）" }
            Write-Host "[ok] hotcopy $Repo -> $Destination"
        }
    }
} finally {
    if (Test-Path $junction) { cmd /c rmdir "$junction" 2>$null | Out-Null }
}
