$ErrorActionPreference = 'Stop'
$log = 'C:\ProgramData\VisualSVN Server\admin\dev-server.log'

# stop whatever already listens on 8099
$conns = Get-NetTCPConnection -LocalPort 8099 -State Listen -ErrorAction SilentlyContinue
foreach ($c in $conns) { Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 400

$env:VSVSN_ADMIN_DEV = '1'
$env:PYTHONUNBUFFERED = '1'
$py = 'C:\Program Files\Python312\python.exe'
$script = 'C:\vsadmin\backend\run.py'

$p = Start-Process -FilePath $py -ArgumentList "`"$script`"" -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput $log -RedirectStandardError "$log.err"
Start-Sleep -Seconds 2
"pid=$($p.Id) started=$(if (-not $p.HasExited) {'yes'} else {'no'})" | Out-File 'C:\ProgramData\VisualSVN Server\admin\dev-status.txt' -Encoding utf8
