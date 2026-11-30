# 规则：编码与文本

## 文件编码

| 类型 | 编码 | BOM |
| --- | --- | --- |
| `.py` / `.js` / `.html` / `.css` / `.md` / `.json` | UTF-8 | 无 |
| `deploy\*.ps1` | UTF-8 | **必须有** |

原因：Windows PowerShell 5.1 读无 BOM 的 UTF-8 会按 ANSI（GBK）解码，中文注释/字符串可能
吞掉引号或 `}`，整个脚本语法错误。本项目 `deploy\` 下所有 `.ps1` 都带 BOM。

## 编辑 PS1 后必须补 BOM

```powershell
$p = 'C:\vsadmin\deploy\install.ps1'
$bytes = [System.IO.File]::ReadAllBytes($p)
if (-not ($bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF)) {
    $text = [System.IO.File]::ReadAllText($p, [System.Text.Encoding]::UTF8)
    [System.IO.File]::WriteAllText($p, $text, (New-Object System.Text.UTF8Encoding($true)))
}
```

语法检查（不执行）：

```powershell
$errors = $null
[System.Management.Automation.Language.Parser]::ParseFile(
  'C:\vsadmin\deploy\install.ps1', [ref]$null, [ref]$errors) | Out-Null
if ($errors) { $errors | ForEach-Object { $_.Message } } else { 'PS_OK' }
```

## PowerShell 5.1 读文件

`Get-Content -Raw` 默认按 ANSI 读，UTF-8 中文会乱码，甚至写回时损坏。读文本用：

```powershell
[System.IO.File]::ReadAllText($path, [System.Text.Encoding]::UTF8)
```

写文本用 `[System.IO.File]::WriteAllText(...)` 显式指定 `UTF8Encoding`。

## cmd 的坑

- `set "VAR="` 是**删除**变量，不是设为空串。需要空值时用哨兵（本项目用 `ROOT`）。
- 批处理里变量值不能含换行；生成 `run-console.cmd` 前对路径/前缀做 `Trim()`。

## 换行

- 源码 `webui\admin\index.html` 是 LF；不要用 `\r\n` 做精确匹配替换（历史 bug：
  安装器按 CRLF 删除 `index-chip.js`，从未匹配）。
- 需要匹配行尾时用正则 `\r?\n` 或容忍空白。

## 乱码判断

`Get-Content` 在控制台显示 `纭畾...` 往往只是**显示编码**问题；用 `read` 工具
（UTF-8）确认文件本身。不要因为控制台乱码就去"修复"文件。
