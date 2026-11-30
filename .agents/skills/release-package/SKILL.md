---
name: release-package
description: Build and verify a vsadmin release zip from a clean commit, and update the release artifact doc.
---

# 出包（release package）

## 前置

- **发布前先 bump `C:\vsadmin\VERSION`**（语义化版本，可带 `-rc1`/`-beta.2`，如 `0.1.1-rc1` → `0.1.1`），包名按版本号
  `vsadmin-<version>.zip`；脚本会校验 VERSION 格式，不要再出现 commit/时间戳命名；
- 工作树干净：`& C:\vsadmin\tools\MinGit\cmd\git.exe -C C:\vsadmin status --porcelain` 为空；
- 所有改动已提交；
- `deploy\*.ps1` 带 UTF-8 BOM（见 `rules/encoding.md`）；
- 测试通过（至少相关的那几个，见 `rules/testing.md`）。

## 步骤

```powershell
# 1. 出包（包名 = VERSION 里的版本号，如 vsadmin-0.1.1-rc1.zip / vsadmin-0.1.1.zip）
powershell -ExecutionPolicy Bypass -File C:\vsadmin\deploy\package-release.ps1

# 2. 校验（8 项，必须全 PASS）
powershell -ExecutionPolicy Bypass -File C:\vsadmin\deploy\verify-release.ps1 `
  -ZipPath "C:\vsadmin-release\vsadmin-<version>.zip" `
  -ReportJson "C:\vsadmin-release\vsadmin-<version>.verify.json"

# 3. 清理旧包，只留最新一套
Get-ChildItem C:\vsadmin-release |
  Where-Object { $_.Name -notmatch '<version>' } |
  Remove-Item -Force
```

## 产物

```
C:\vsadmin-release\
  vsadmin-<version>.zip
  vsadmin-<version>.zip.sha256
  vsadmin-<version>.verify.json
  RELEASE-<version>.json
```

## 更新文档

编辑 `docs/release-artifact.md`：

- 包名、SHA-256（取 `.sha256` 第一列）、文件数；
- 本次变更（按版本小节，写"为什么"）；
- 安装/热修命令（生产 `D:\SVNRepo`、`D:\模板仓库`）；
- 已知问题。

然后提交文档。

## 常见失败

| 现象 | 原因 / 处理 |
| --- | --- |
| `working tree is dirty` | 先提交；不要在脏树上出正式包 |
| `verify` 的 sha 不匹配 | zip 被改动；重新出包 |
| `Python 语法可编译` FAIL | `python -m py_compile` 定位 |
| 包体积异常大 | 检查是否混入 `__pycache__`、备份、`deploy\python` 以外的大文件 |

注意：包内的 `docs/release-artifact.md` 通常是出包**前**的版本（文档在出包后更新），
以仓库里的文档为准。

## 发布门槛（强制，v84 起）

正式发布（打 zip / 上生产）前必须完成 `AGENTS.md` 的“发布门槛”三关，本技能只负责出包，
但不能替它放行：

- `python tests\ux_gate.py` 30/30 通过（真实浏览器：命令面板、文件预览、目录 URL、
  弹窗焦点、窄屏文件名、普通账号边界）；
- `nativeshell_smoke.py` + `preview_live.py` + 相关单元测试全过；
- 本版本 ≥4 份普通用户验收报告（`docs/walk/ux-*.md`）已产出，P0/P1 清零；
- 生产只读补测完成（`svn.example.com` 只做 GET，不点写操作）。

上述结果写进 `docs/release-artifact.md` 的发布说明；缺任何一项不要出正式包。

### 回归总入口（必须先全绿）

```powershell
python C:\vsadmin\tests\run_release_checks.py --with-smoke --with-preview-live --with-sim-prod
```

一条命令跑完 UX 门槛 + 全部单元/回归测试 + NativeShell smoke + 预览链路；
任一套件失败不要出正式包。报告：`docs/walk/release-checks.json`。
