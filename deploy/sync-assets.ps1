param(
    [switch]$SkipBackup
)
$ErrorActionPreference = 'Stop'
$log = 'C:\ProgramData\VisualSVN Server\dsh\deploy-assets.log'
"=== $(Get-Date -Format o) ===" | Out-File $log -Encoding utf8

$src = 'C:\vsadmin'
$webui = 'C:\Program Files\VisualSVN Server\WebUI'
$htdocs = 'C:\Program Files\VisualSVN Server\htdocs'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$backup = "C:\ProgramData\VisualSVN Server\dsh\backup\$stamp"

if (-not $SkipBackup) {
    New-Item -ItemType Directory -Force -Path "$backup\WebUI", "$backup\htdocs" | Out-Null
    robocopy $webui "$backup\WebUI" /E /NFL /NDL /NJH /NJS /NP | Out-Null
    robocopy $htdocs "$backup\htdocs" /E /NFL /NDL /NJH /NJS /NP | Out-Null
    "backup -> $backup" | Out-File $log -Append
}

# webui: assets + branding patch + admin SPA
robocopy "$src\webui" $webui /E /XD admin /NFL /NDL /NJH /NJS /NP | Out-Null
"webui synced (exit=$LASTEXITCODE)" | Out-File $log -Append

# htdocs: landing page
robocopy "$src\htdocs" $htdocs /E /NFL /NDL /NJH /NJS /NP | Out-Null
"htdocs synced (exit=$LASTEXITCODE)" | Out-File $log -Append

"done" | Out-File $log -Append
