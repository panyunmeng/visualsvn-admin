#requires -Version 5.1
<#
.SYNOPSIS
  rc23 提交前置拦截守卫：策略判定 + 审计（默认只警告不阻断，异常一律 fail-open 放行）。

.DESCRIPTION
  由每个仓库的 hooks\pre-commit.cmd 薄 wrapper 调用：
    precommit-guard.ps1 -RepoPath <repo> -Txn <txn>
  也可用 -Evaluate 做纯判定（单测/自检，不调 svnlook）。
  任何内部异常都记 fail-open 审计并 exit 0，绝不阻断提交；只有“策略命中且 mode=block”才 exit 1。
#>
[CmdletBinding()]
param(
    [string]$RepoPath = "",
    [string]$Txn = "",
    [string]$DataDir = $env:VSVSN_ADMIN_DATA,
    [string]$PolicyPath = "",
    [string]$Mode = "",
    [switch]$Evaluate,
    [string]$Message = "",
    [string]$MessageFile = "",
    [string]$ChangedFiles = "[]",
    [string]$RepoName = "",
    [int]$SvnlookTimeoutSeconds = 8
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
try { $OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

function Get-PolicyValue {
    param($Root, [string[]]$Path, $Default)
    $node = $Root
    foreach ($key in $Path) {
        if ($null -eq $node -or -not ($node.PSObject.Properties.Name -contains $key)) { return $Default }
        $node = $node.$key
    }
    if ($null -eq $node) { return $Default }
    return $node
}

function ConvertFrom-Bytes {
    param([byte[]]$Data)
    if ($null -eq $Data -or $Data.Length -eq 0) { return "" }
    try {
        $utf8 = New-Object System.Text.UTF8Encoding($false, $true)
        return $utf8.GetString($Data)
    } catch {
        try { return [System.Text.Encoding]::GetEncoding(936).GetString($Data) }
        catch { return [System.Text.Encoding]::UTF8.GetString($Data) }
    }
}

function Invoke-Svnlook {
    param([string[]]$Arguments)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $script:Svnlook
    $quoted = @()
    foreach ($item in $Arguments) {
        $quoted += '"' + ([string]$item).Replace('"', '\"') + '"'
    }
    $psi.Arguments = ($quoted -join ' ')
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $proc = [System.Diagnostics.Process]::Start($psi)
    $stdout = New-Object System.IO.MemoryStream
    $proc.StandardOutput.BaseStream.CopyTo($stdout)
    $stderr = $proc.StandardError.ReadToEnd()
    if (-not $proc.WaitForExit($SvnlookTimeoutSeconds * 1000)) {
        try { $proc.Kill() } catch { }
        throw "svnlook 超时（>${SvnlookTimeoutSeconds}s）"
    }
    if ($proc.ExitCode -ne 0) { throw ("svnlook 失败：" + $stderr.Trim()) }
    return ,$stdout.ToArray()
}


function Invoke-ProcessUtf8 {
    param([string]$FilePath, [string[]]$Arguments)
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $FilePath
    $quoted = @()
    foreach ($item in $Arguments) { $quoted += '"' + ([string]$item).Replace('"', '\"') + '"' }
    $psi.Arguments = ($quoted -join ' ')
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $proc = [System.Diagnostics.Process]::Start($psi)
    $stdout = New-Object System.IO.MemoryStream
    $proc.StandardOutput.BaseStream.CopyTo($stdout)
    $stderr = $proc.StandardError.ReadToEnd()
    $proc.WaitForExit()
    $text = ConvertFrom-Bytes $stdout.ToArray()
    if ($proc.ExitCode -ne 0) { throw ("进程失败：" + $stderr.Trim()) }
    return $text
}

function Write-Audit {
    param($Entry)
    try {
        if (-not $script:AuditPath) { return }
        $dir = Split-Path -Parent $script:AuditPath
        if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
        $line = $Entry | ConvertTo-Json -Compress -Depth 6
        [System.IO.File]::AppendAllText($script:AuditPath, $line + "`n",
            (New-Object System.Text.UTF8Encoding($false)))
    } catch { }
}

function Write-Reason {
    param([string]$Text, [string]$Kind = "warn")
    $prefix = if ($Kind -eq "block") { "提交被拦截：" } else { "Warning: " }
    try { [Console]::Error.WriteLine($prefix + $Text) } catch { }
}

$script:Svnlook = ""
foreach ($candidate in @(
        (Join-Path $env:ProgramFiles 'VisualSVN Server\bin\svnlook.exe'),
        'C:\Program Files\VisualSVN Server\bin\svnlook.exe')) {
    if (Test-Path $candidate) { $script:Svnlook = $candidate; break }
}
if (-not $DataDir) { $DataDir = 'D:\VSAdminData' }
if (-not $PolicyPath) { $PolicyPath = Join-Path $DataDir 'hooks\precommit-policy.json' }
$script:AuditPath = Join-Path $DataDir 'logs\precommit-audit.jsonl'

# ---------------------------------------------------------------- 默认策略 --
$defaults = [pscustomobject]@{
    mode = 'warn'
    max_files_scanned = 200
    max_seconds = 1.8
    message = [pscustomobject]@{ enabled = $true; severity = 'block' }
    file_size_mb = [pscustomobject]@{ block_above = 50; warn_above = 20 }
    forbidden_extensions = @('.tmp', '.log', '.bak', '.db', '.exe', '.dll', '.pdb', '.obj')
    forbidden_names = @('Thumbs.db')
    forbidden_paths = @('__pycache__/', '/.vs/', '/obj/', '/.git/', '_tmp')
    repo_type = [pscustomobject]@{
        product_pattern = '^26\d{3}_'
        product_allowed_paths = @('bin/', '生产HEX/', '*.hex')
        code_forbidden_paths = @('bin/', '/obj/', '/Debug/', '/Release/')
        code_forbidden_extensions = @('.dll', '.pdb', '.exe', '.obj', '.map')
    }
    audit = [pscustomobject]@{ jsonl = 'logs/precommit-audit.jsonl'; keep_days = 180 }
    python = 'C:\Program Files\Python312\python.exe'
}

$exitCode = 0
$started = Get-Date
try {
    # ------------------------------------------------------------ 加载策略 --
    $policy = $defaults
    if (Test-Path $PolicyPath) {
        $raw = [System.IO.File]::ReadAllText($PolicyPath, [System.Text.Encoding]::UTF8)
        $loaded = $raw | ConvertFrom-Json
        $policy = $loaded
    }
    $effectiveMode = if ($Mode) { $Mode } else { [string](Get-PolicyValue $policy @('mode') 'warn') }
    $effectiveMode = $effectiveMode.ToLowerInvariant()
    if ($effectiveMode -notin @('warn', 'block')) { $effectiveMode = 'warn' }

    # ------------------------------------------------------------ 收集输入 --
    $violations = New-Object System.Collections.ArrayList
    $fileList = New-Object System.Collections.ArrayList
    $messageText = $Message
    if ($MessageFile -and (Test-Path $MessageFile)) {
        $messageText = [System.IO.File]::ReadAllText($MessageFile, [System.Text.Encoding]::UTF8)
    }
    $name = $RepoName
    if ($Evaluate) {
        foreach ($item in ($ChangedFiles | ConvertFrom-Json)) {
            [void]$fileList.Add([pscustomobject]@{ path = [string]$item.path; size = [int]$item.size })
        }
    } else {
        if (-not $RepoPath -or -not $Txn) { throw "缺少 RepoPath/Txn" }
        if (-not $script:Svnlook -or -not (Test-Path $script:Svnlook)) { throw "找不到 svnlook.exe" }
        if (-not $name) { $name = Split-Path -Leaf $RepoPath }
        $messageText = ConvertFrom-Bytes (Invoke-Svnlook @('log', $RepoPath, '-t', $Txn))
        $changedRaw = ConvertFrom-Bytes (Invoke-Svnlook @('changed', $RepoPath, '-t', $Txn))
        $maxFiles = [int](Get-PolicyValue $policy @('max_files_scanned') 200)
        $changedCount = 0
        foreach ($line in ($changedRaw -split "`r?`n")) {
            if (-not $line.Trim()) { continue }
            if ($line -notmatch '^[A-Za-z]+\s+(.+)$') { continue }
            $path = $matches[1].Trim()
            if ($path.EndsWith('/')) { continue }
            $changedCount++
            if ($changedCount -gt $maxFiles) {
                [void]$violations.Add([pscustomobject]@{ rule = 'files:too-many'; severity = 'warn';
                        path = '' ; detail = "变更文件超过 $maxFiles 个，只检查前 $maxFiles 个" })
                break
            }
            $size = 0
            $sizeSource = ''
            foreach ($sizeArgs in @(
                    @('-t', $Txn, 'filesize', $RepoPath, $path),
                    @('filesize', $RepoPath, '-t', $Txn, $path))) {
                try {
                    $sizeText = ConvertFrom-Bytes (Invoke-Svnlook $sizeArgs).Trim()
                    if ($sizeText -match '^\d+$') {
                        $size = [int64]$sizeText
                        $sizeSource = 'filesize'
                        break
                    }
                } catch { }
            }
            if ($size -eq 0 -and $sizeSource -eq '') {
                try {
                    $blob = Invoke-Svnlook @('-t', $Txn, 'cat', $RepoPath, $path)
                    $size = $blob.Length
                    $sizeSource = 'cat'
                } catch { }
            }
            [void]$fileList.Add([pscustomobject]@{ path = $path; size = $size })
        }
    }

    # ------------------------------------------------------------ 消息规则 --
    if ([bool](Get-PolicyValue $policy @('message', 'enabled') $true)) {
        $messageRule = [string](Get-PolicyValue $policy @('message', 'severity') 'block')
        try {
            $python = [string](Get-PolicyValue $policy @('python') 'C:\Program Files\Python312\python.exe')
            $cli = [string](Get-PolicyValue $policy @('message_cli') '')
            if (-not $cli) { $cli = Join-Path $PSScriptRoot 'precommit_message.py' }
            if (-not ((Test-Path $python) -and (Test-Path $cli))) {
                [void]$violations.Add([pscustomobject]@{ rule = 'message:check-skipped'; severity = 'warn';
                        path = ''; detail = "消息规则检查不可用（python 或检查脚本缺失），仅警告" })
            }
            if ((Test-Path $python) -and (Test-Path $cli)) {
                $tmp = Join-Path ([System.IO.Path]::GetTempPath()) ('precommit-msg-' + [guid]::NewGuid().ToString('N') + '.txt')
                [System.IO.File]::WriteAllText($tmp, [string]$messageText, (New-Object System.Text.UTF8Encoding($false)))
                try {
                    $jsonText = Invoke-ProcessUtf8 -FilePath $python -Arguments @($cli, $tmp)
                } finally {
                    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
                }
                $verdict = $jsonText | ConvertFrom-Json
                if ($verdict.verdict -eq 'low') {
                    $labels = ($verdict.reasons -join '；')
                    [void]$violations.Add([pscustomobject]@{ rule = 'message:quality'; severity = $messageRule;
                            path = ''; detail = "提交说明过短/无实义/像占位：$labels" })
                }
            }
        } catch {
            [void]$violations.Add([pscustomobject]@{ rule = 'message:check-skipped'; severity = 'warn';
                    path = ''; detail = "消息规则检查失败（已放行）：$($_.Exception.Message)" })
        }
    }

    # ------------------------------------------------------ 文件/路径/仓类型 --
    $productPattern = [string](Get-PolicyValue $policy @('repo_type', 'product_pattern') '^26\d{3}_')
    $isProduct = $name -match $productPattern
    $forbiddenExt = @(Get-PolicyValue $policy @('forbidden_extensions') @())
    $forbiddenNames = @(Get-PolicyValue $policy @('forbidden_names') @('Thumbs.db'))
    $forbiddenPaths = @(Get-PolicyValue $policy @('forbidden_paths') @())
    $blockMb = [double](Get-PolicyValue $policy @('file_size_mb', 'block_above') 50)
    $warnMb = [double](Get-PolicyValue $policy @('file_size_mb', 'warn_above') 20)
    $codeForbiddenPaths = @(Get-PolicyValue $policy @('repo_type', 'code_forbidden_paths') @())
    $codeForbiddenExt = @(Get-PolicyValue $policy @('repo_type', 'code_forbidden_extensions') @())

    $limitSeconds = [double](Get-PolicyValue $policy @('max_seconds') 1.8)
    foreach ($file in $fileList) {
        $path = [string]$file.path
        $lower = $path.ToLowerInvariant()
        $leaf = ($path -split '/')[-1]
        $sizeMb = [double]$file.size / 1048576.0

        if ($sizeMb -gt $blockMb) {
            [void]$violations.Add([pscustomobject]@{ rule = 'file:too-large'; severity = 'block'; path = $path;
                    detail = ("文件 {0:N1} MB，超过 {1} MB 上限" -f $sizeMb, $blockMb) })
        } elseif ($sizeMb -gt $warnMb) {
            [void]$violations.Add([pscustomobject]@{ rule = 'file:large'; severity = 'warn'; path = $path;
                    detail = ("文件 {0:N1} MB，超过提醒阈值 {1} MB" -f $sizeMb, $warnMb) })
        }
        foreach ($ext in $forbiddenExt) {
            $extText = ([string]$ext).ToLowerInvariant()
            if ($extText -and $lower.EndsWith($extText)) {
                [void]$violations.Add([pscustomobject]@{ rule = 'file:forbidden-ext'; severity = 'block';
                        path = $path; detail = "禁止提交的文件类型：$extText" })
                break
            }
        }
        foreach ($forbidden in $forbiddenNames) {
            if ($leaf.ToLowerInvariant() -eq ([string]$forbidden).ToLowerInvariant()) {
                [void]$violations.Add([pscustomobject]@{ rule = 'file:forbidden-name'; severity = 'block';
                        path = $path; detail = "禁止提交的文件：$forbidden" })
            }
        }
        foreach ($pattern in $forbiddenPaths) {
            if ($lower.Contains(([string]$pattern).ToLowerInvariant())) {
                [void]$violations.Add([pscustomobject]@{ rule = 'path:forbidden'; severity = 'block';
                        path = $path; detail = "禁止提交的路径：$pattern" })
                break
            }
        }
        if (-not $isProduct) {
            foreach ($pattern in $codeForbiddenPaths) {
                if ($lower.Contains(([string]$pattern).ToLowerInvariant())) {
                    [void]$violations.Add([pscustomobject]@{ rule = 'repo:build-artifact'; severity = 'block';
                            path = $path; detail = "代码/资料仓禁止提交构建产物：$pattern" })
                    break
                }
            }
            foreach ($ext in $codeForbiddenExt) {
                if ($lower.EndsWith(([string]$ext).ToLowerInvariant())) {
                    [void]$violations.Add([pscustomobject]@{ rule = 'repo:build-artifact'; severity = 'block';
                            path = $path; detail = "代码/资料仓禁止提交构建产物：$ext" })
                    break
                }
            }
        }
        if (((Get-Date) - $started).TotalSeconds -gt $limitSeconds) {
            [void]$violations.Add([pscustomobject]@{ rule = 'guard:timeout'; severity = 'warn';
                    path = ''; detail = "检查耗时超过 ${limitSeconds}s，后续文件仅警告放行" })
            break
        }
    }

    $blocked = @($violations | Where-Object { $_.severity -eq 'block' })
    $warned = @($violations | Where-Object { $_.severity -ne 'block' })
    $action = 'pass'
    if ($blocked.Count -gt 0 -and $effectiveMode -eq 'block') {
        $action = 'block'
        foreach ($item in $blocked) {
            $label = if ($item.path) { "$($item.path)：$($item.detail)" } else { $item.detail }
            Write-Reason $label 'block'
        }
        Write-Reason ("共 {0} 项不符合提交规范；如确需提交，请联系管理员或在策略中调整为 warn。" -f $blocked.Count) 'block'
        $exitCode = 1
    } elseif ($blocked.Count -gt 0 -or $warned.Count -gt 0) {
        $action = 'warn'
        foreach ($item in ($blocked + $warned)) {
            $label = if ($item.path) { "$($item.path)：$($item.detail)" } else { $item.detail }
            Write-Reason $label 'warn'
        }
        if ($blocked.Count -gt 0 -and $effectiveMode -ne 'block') {
            Write-Reason ("当前为警告模式（mode=warn），共 {0} 项不符合规范但已放行。" -f $blocked.Count) 'warn'
        }
    }

    Write-Audit ([pscustomobject]@{
            ts = (Get-Date).ToString('o')
            user = $env:USERNAME
            repo = $name
            txn = $Txn
            action = $action
            mode = $effectiveMode
            message_len = ([string]$messageText).Trim().Length
            files = $fileList.Count
            violations = @($violations)
            elapsed_ms = [int]((Get-Date) - $started).TotalMilliseconds
        })
} catch {
    try {
        Write-Audit ([pscustomobject]@{
                ts = (Get-Date).ToString('o')
                user = $env:USERNAME
                repo = $RepoName
                txn = $Txn
                action = 'fail-open'
                mode = if ($Mode) { $Mode } else { 'warn' }
                error = $_.Exception.Message
            })
    } catch { }
    Write-Reason ("守卫自身异常，已放行（fail-open）：" + $_.Exception.Message) 'warn'
    $exitCode = 0
}

exit $exitCode
