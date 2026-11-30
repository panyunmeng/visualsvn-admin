# 配置「提交规范」日志质量判定 / 代码语义评审的 LLM 后端（硅基流动 / DeepSeek）。
#
# 定稿策略（用户确认）：
#   * 初判：硅基流动 4 个免费模型（有序兜底 + 熔断 + 429 退避），承担全部提交量；
#   * 初判 low 才用 deepseek-flash 复核一次（两个都 low 才落 LOW）；
#   * 语义评审：deepseek-flash（v4-pro 可作可选兜底，默认不启用）。
# 密钥不进仓库、不进发布 zip、不写 admin.db：只写数据目录下的 quality-llm.json
#（开发机默认 %LOCALAPPDATA%\vsadmin-dev\llm-config.json），ACL 收紧到管理员/SYSTEM。
#
# 用法：
#   .\configure-quality-llm.ps1                                   # 交互输入密钥，两个用途都配
#   .\configure-quality-llm.ps1 -DataDir D:\VSAdminData -Machine
#   .\configure-quality-llm.ps1 -Purpose judge -SkipSelfTest
#
# 退出码：0 = 配置完成且自检通过；2 = 配置已写但连通性/模型自检失败（说明用途）；
#         1 = 参数或写入错误。

[CmdletBinding()]
param(
    [ValidateSet('siliconflow', 'deepseek')][string]$Provider = 'siliconflow',
    [ValidateSet('judge', 'review', 'both')][string]$Purpose = 'both',
    [string]$Model = '',
    [string]$ApiKey = '',
    [string]$ConfirmApiKey = '',
    [string]$ReviewApiKey = '',
    [string]$DataDir = '',
    [string]$ConfigPath = '',
    [switch]$Machine,
    [switch]$NoEnv,
    [switch]$SkipSelfTest,
    [switch]$NoTest
)

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

function Write-Step([string]$Text) { Write-Host "[*] $Text" }
function Write-Ok([string]$Text)   { Write-Host "[PASS] $Text" -ForegroundColor Green }
function Write-Warn2([string]$Text){ Write-Host "[WARN] $Text" -ForegroundColor Yellow }
function Fail([string]$Text)       { Write-Host "[FAIL] $Text" -ForegroundColor Red; exit 1 }

$providerBase = @{
    siliconflow = 'https://api.siliconflow.cn/v1'
    deepseek    = 'https://api.deepseek.com/v1'
}
$freeModels  = @('Qwen/Qwen3-8B', 'Qwen/Qwen3.5-4B', 'THUDM/GLM-Z1-9B-0414',
                 'deepseek-ai/DeepSeek-R1-0528-Qwen3-8B')
$confirmModel = 'deepseek-flash'
$reviewModel  = 'deepseek-flash'

function Read-Secret([string]$Prompt) {
    $secure = Read-Host -AsSecureString $Prompt
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
}

if ($Provider -eq 'siliconflow') { $judgeBase = $providerBase.siliconflow } else { $judgeBase = $providerBase.deepseek }
$judgeModels = if ($Model) {
    @($Model.Split(',') | ForEach-Object { $_.Trim() } | Where-Object { $_ })
} elseif ($Provider -eq 'siliconflow') {
    @($freeModels)
} else {
    @($confirmModel)
}
if ($judgeModels.Count -eq 0) { Fail 'Model 为空' }

if (-not $ApiKey) { $ApiKey = Read-Secret '请输入初判模型（' + $Provider + '）的 API Key（不回显）' }
if ($ApiKey -notmatch '^sk-[A-Za-z0-9_-]{20,}$') { Fail "ApiKey 形态不合法：应以 sk- 开头且长度 >= 23" }

if ($Purpose -in @('judge', 'both') -and -not $ConfirmApiKey) {
    if ($env:DEEPSEEK_API_KEY) { $ConfirmApiKey = $env:DEEPSEEK_API_KEY }
    else { $ConfirmApiKey = Read-Secret '请输入低质量复核模型（deepseek-flash）的 API Key（回车跳过则退化为“初判 Low 即 Low”）' }
}
if ($Purpose -in @('review', 'both') -and -not $ReviewApiKey) {
    if ($ConfirmApiKey) { $ReviewApiKey = $ConfirmApiKey }
    elseif ($env:DEEPSEEK_API_KEY) { $ReviewApiKey = $env:DEEPSEEK_API_KEY }
    else { $ReviewApiKey = Read-Secret '请输入语义评审模型（deepseek-flash）的 API Key' }
}
if ($ConfirmApiKey -and $ConfirmApiKey -notmatch '^sk-[A-Za-z0-9_-]{20,}$') { Fail 'ConfirmApiKey 形态不合法' }
if ($ReviewApiKey -and $ReviewApiKey -notmatch '^sk-[A-Za-z0-9_-]{20,}$') { Fail 'ReviewApiKey 形态不合法' }

if (-not $ConfigPath) {
    if ($DataDir) {
        if (-not (Test-Path -LiteralPath $DataDir)) { Fail "数据目录不存在：$DataDir（先确认控制台已安装）" }
        $ConfigPath = Join-Path $DataDir 'quality-llm.json'
    } else {
        $devDir = Join-Path $env:LOCALAPPDATA 'vsadmin-dev'
        if (-not (Test-Path -LiteralPath $devDir)) { New-Item -ItemType Directory -Path $devDir | Out-Null }
        $ConfigPath = Join-Path $devDir 'llm-config.json'
    }
}

$lowConfirm = [ordered]@{
    provider = 'deepseek'
    base_url = $providerBase.deepseek
    model    = $confirmModel
    api_key  = $ConfirmApiKey
}
$payload = [ordered]@{
    enabled              = $true
    quality_mode         = 'auto'
    judge                = [ordered]@{
        provider  = $Provider
        base_url  = $judgeBase
        models    = @($judgeModels)
        api_key   = $ApiKey
        low_confirm = $lowConfirm
    }
    review               = [ordered]@{
        enabled  = ($Purpose -in @('review', 'both'))
        provider = 'deepseek'
        base_url = $providerBase.deepseek
        models   = @($reviewModel)
        api_key  = $ReviewApiKey
    }
    per_model_timeout_sec     = 25
    circuit_breaker_failures  = 3
    cooldown_sec              = 300
    updated_at                = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
}

Write-Step "写入配置：$ConfigPath"
[IO.File]::WriteAllText($ConfigPath, ($payload | ConvertTo-Json -Depth 6),
                        (New-Object System.Text.UTF8Encoding($false)))
try {
    & icacls.exe $ConfigPath /inheritance:r /grant:r "Administrators:(R,W)" "SYSTEM:(R,W)" "$($env:USERNAME):(R,W)" | Out-Null
    Write-Ok '配置 ACL 已收紧到 Administrators/SYSTEM/当前账号'
} catch {
    Write-Warn2 'ACL 收紧失败（文件已写入）：请手工确认只有管理员可读'
}

if (-not $NoEnv) {
    $scope = if ($Machine) { 'Machine' } else { 'User' }
    try {
        [Environment]::SetEnvironmentVariable('QUALITY_LLM_API_KEY', $ApiKey, $scope)
        [Environment]::SetEnvironmentVariable('QUALITY_LLM_BASE_URL', $judgeBase, $scope)
        [Environment]::SetEnvironmentVariable('QUALITY_LLM_MODEL', ($judgeModels -join ','), $scope)
        Write-Ok "环境变量已写入（$scope）：QUALITY_LLM_API_KEY / QUALITY_LLM_BASE_URL / QUALITY_LLM_MODEL"
        if ($ConfirmApiKey) {
            [Environment]::SetEnvironmentVariable('DEEPSEEK_API_KEY', $ConfirmApiKey, $scope)
            Write-Ok "环境变量已写入（$scope）：DEEPSEEK_API_KEY（低质量复核/评审用）"
        }
    } catch {
        Write-Warn2 "写环境变量失败：$($_.Exception.Message)（配置文件已写好，不影响使用）"
    }
}

if ($SkipSelfTest -or $NoTest) {
    Write-Step '已跳过自检（-SkipSelfTest）'
    exit 0
}

$uri = [Uri]$judgeBase
try {
    $tcp = New-Object System.Net.Sockets.TcpClient
    $async = $tcp.BeginConnect($uri.Host, 443, $null, $null)
    if (-not $async.AsyncWaitHandle.WaitOne(5000)) { throw 'timeout' }
    $tcp.EndConnect($async)
    $tcp.Close()
    Write-Ok "TCP 443 可达：$($uri.Host)"
} catch {
    Write-Warn2 "TCP 443 不可达：$($uri.Host)（若该机器确认无外网，属预期：由能出网的机器跑 worker）"
    Write-Warn2 '配置已写好，本次跳过模型自检。'
    exit 2
}

function Invoke-Chat([string]$BaseUrl, [string]$Key, [string]$ModelName, [string]$Text, [int]$MaxTokens, [switch]$Raw) {
    if (-not $Key) { throw '缺少 API Key' }
    $headers = @{ Authorization = "Bearer $Key"; 'Content-Type' = 'application/json' }
    $body = @{
        model           = $ModelName
        temperature     = 0
        max_tokens      = $MaxTokens
        messages        = @(
            @{ role = 'system'; content = '只输出 JSON，不要额外文字。' },
            @{ role = 'user'; content = $Text }
        )
        enable_thinking = $false
    } | ConvertTo-Json -Depth 6
    $response = Invoke-RestMethod -Method Post -Uri ($BaseUrl.TrimEnd('/') + '/chat/completions') `
        -Headers $headers -Body ([Text.Encoding]::UTF8.GetBytes($body)) -TimeoutSec 40
    $content = $response.choices[0].message.content
    if ($Raw) { return [string]$content }
    if (-not $content) { throw '返回内容为空' }
    # 模型可能返回 JSON 数组（review）或对象（judge）：优先取最早出现的 [ 或 { 起始，
    # 用对应的收尾符号截取；否则数组响应会被截成单个对象，review 自检永远误报失败。
    $startArr = $content.IndexOf('[')
    $endArr = $content.LastIndexOf(']')
    $startObj = $content.IndexOf('{')
    $endObj = $content.LastIndexOf('}')
    if ($startArr -ge 0 -and $endArr -gt $startArr -and ($startObj -lt 0 -or $startArr -lt $startObj)) {
        return (($content.Substring($startArr, $endArr - $startArr + 1)) | ConvertFrom-Json)
    }
    if ($startObj -ge 0 -and $endObj -gt $startObj) {
        return (($content.Substring($startObj, $endObj - $startObj + 1)) | ConvertFrom-Json)
    }
    throw '未返回 JSON'
}

$failedPurposes = @()
if ($Purpose -in @('judge', 'both')) {
    try {
        $result = Invoke-Chat $judgeBase $ApiKey $judgeModels[0] `
            '判断这条 SVN 日志是否写清了改动，输出 {"verdict":"ok|low"}：修复 GDJ206 轨道锯电机堵转误报（过零滤波参数调整）' 160
        if ($result.verdict -notin @('ok', 'low')) { throw "verdict 非法：$($result.verdict)" }
        Write-Ok "judge 自检通过（$($judgeModels[0])）：verdict=$($result.verdict)"
    } catch {
        Write-Host "[FAIL] judge 自检失败：$($_.Exception.Message)" -ForegroundColor Red
        $failedPurposes += 'judge'
    }
}
if ($Purpose -in @('judge', 'both') -and $ConfirmApiKey) {
    try {
        $result = Invoke-Chat $providerBase.deepseek $ConfirmApiKey $confirmModel `
            '判断这条 SVN 日志是否写清了改动，输出 {"verdict":"ok|low"}：提交程序' 160
        if ($result.verdict -notin @('ok', 'low')) { throw "verdict 非法：$($result.verdict)" }
        Write-Ok "低质量复核自检通过（$confirmModel）：verdict=$($result.verdict)"
    } catch {
        Write-Host "[FAIL] 低质量复核自检失败：$($_.Exception.Message)" -ForegroundColor Red
        $failedPurposes += 'low_confirm'
    }
}
if ($Purpose -in @('review', 'both')) {
    try {
        # review 是"零意见也合法"的接口：模型常直接返回 []（PowerShell 5.1 把 [] 解析成 $null），
        # 也可能只思考不输出 content；这些都不该判定"配置失败"。
        $raw = Invoke-Chat $providerBase.deepseek $ReviewApiKey $reviewModel `
            "审查这段 diff，返回 JSON 数组，每项含 path/line/severity/info（没有问题就返回 []）：`n--- a/src/main.c`n+++ b/src/main.c`n@@ -1,2 +1,2 @@`n-int a = 1;`n+int a = 2;" 800 -Raw
        $trimmed = ([string]$raw).Trim()
        if (-not $trimmed -or $trimmed -eq '[]') {
            Write-Ok "review 自检通过（$reviewModel）：0 条意见"
        } else {
            $startArr = $trimmed.IndexOf('[')
            $endArr = $trimmed.LastIndexOf(']')
            if ($startArr -lt 0 -or $endArr -le $startArr) { throw '未返回 JSON 数组' }
            $arr = ($trimmed.Substring($startArr, $endArr - $startArr + 1) | ConvertFrom-Json)
            $count = @($arr | Where-Object { $_ -ne $null }).Count
            Write-Ok "review 自检通过（$reviewModel）：返回 $count 条意见"
        }
    } catch {
        Write-Host "[FAIL] review 自检失败：$($_.Exception.Message)" -ForegroundColor Red
        $failedPurposes += 'review'
    }
}

if ($failedPurposes.Count) {
    Write-Host "[WARN] 配置已写入，但以下用途自检失败：$($failedPurposes -join '、')" -ForegroundColor Yellow
    exit 2
}
Write-Ok '全部自检通过'
exit 0
