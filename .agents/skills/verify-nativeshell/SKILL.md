---
name: verify-nativeshell
description: Run the NativeShell acceptance suite against the source SPA and the live console, and interpret failures.
---

# NativeShell 验收

## 运行

```powershell
python C:\vsadmin\tests\nativeshell_smoke.py        # 期望 37/37
python C:\vsadmin\tests\test_visibility_cache.py    # 期望 10/10
python C:\vsadmin\tests\test_config_prefix.py       # 期望 4/4
```

退出码 0 才算通过；报告写到 `docs\walk\nativeshell-smoke.json`。

## 前置

- 本机 Apache（80）和控制台（8099）在跑；
- Edge 位于 `C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe`；
- `python -c "import websocket"` 可用（`websocket-client`）；
- 管理员凭据：环境变量 `VSVSN_TEST_ADMIN_USER` / `VSVSN_TEST_ADMIN_PASS`，
  未设置时用脚本默认值（不要写进文档）。

## smoke 做什么

- 在 `127.0.0.1:8123`（管理员）和 `:8124`（普通账号）启动临时静态服务，
  按安装器的方式托管**源码** SPA：`/!/` 重写 index、`/!/static/*` 读源码、
  `/!/api/*` 带 Basic 反代到真实 Apache → 真控制台；
- 无头 Edge 校验：6 个视图、仓库详情「历史 ↔ 概览」、提交差异（按文件分组/增删着色/文件头）、
  索引 chip、导出链接、普通账号概览无统计卡且不请求 `/stats` `/system`、Basic 重认证挑战；
- 普通账号用临时 `smokeviewer`，结束时停用；不写仓库、不改已安装 WebUI。

## 常见失败

| 现象 | 处理 |
| --- | --- |
| `测试用普通账号可用` FAIL | 上一次删除了账号且归档；脚本会清归档重试；仍失败看控制台日志 |
| 普通账号页面 401 | `ensure_viewer` 没成功；检查 `vsadmin` 是否在运行 |
| `视图 #xxx 渲染` FAIL | 对应 API 5xx/超时；看 `C:\ProgramData\VisualSVN Server\admin\console.log` |
| `索引 chip` FAIL | `/!/api/index/status` 不通；确认 Apache 反代与 token |
| 端口占用 | 关闭残留 python/Edge，或设 `VSVSN_SMOKE_PORT` |
| 浏览器启动失败 | 确认 Edge 路径；清理 `%TEMP%\vsadmin-smoke-*` |

## 注意

- smoke 测的是 **源码 SPA + 线上后端**：后端改动必须安装/重启控制台后才会体现在 API；
  只改前端时可以直接跑。
- 不要在生产跑（会创建临时账号、写审计）；测试机可以。
- 跑完 Python 后提交前还原 `backend/__pycache__`：
  `& C:\vsadmin\tools\MinGit\cmd\git.exe -C C:\vsadmin checkout -- backend/__pycache__`
- 测试失败先读报告 JSON 的 `detail`，不要盲目重跑。
\r

## 发布前 UX 门槛

NativeShell smoke 只覆盖“能打开、不报错”，正式发布还要一起跑：

```powershell
python C:\vsadmin\tests\ux_gate.py     # 30 项真实浏览器 UX 门槛，期望 30/30
```

`ux_gate.py` 用 `tests/uxlab.py` 从源码起隔离控制台（临时数据目录 + 示例仓库副本），
不依赖 Apache/8099，也不需要管理员。报告：`docs/walk/ux-gate.json`。
它只守住最容易回归的路径；完整验收仍按 AGENTS.md 的“发布门槛”安排 ≥4 个视角的
普通用户验收（报告在 `docs/walk/ux-*.md`）。

### 回归总入口

```powershell
python C:\vsadmin\tests\run_release_checks.py --with-smoke --with-preview-live
```

单跑 smoke 只是其中一环；正式发布看总入口的汇总结果（`docs/walk/release-checks.json`）。
