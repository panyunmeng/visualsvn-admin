# 端到端验证套件

用真实浏览器（headless Edge + Chrome DevTools Protocol）以不同角色跑完整工作流，
而不是看图说话。每次运行会创建临时仓库/账户，结束后自动清理。

## 前置

- 控制台与本机 VisualSVN Server 正常（默认经 Apache `http://127.0.0.1/` 访问）
- 已装 Python 3.12，并安装一个依赖：`python -m pip install websocket-client`
- 机器上有 Edge：`C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe`

## 运行

```powershell
$env:VSVSN_TEST_ADMIN_USER  = "svnadmin"
$env:VSVSN_TEST_ADMIN_PASS  = "<管理员密码>"
$env:VSVSN_TEST_VIEWER_USER = "alice"        # 可选：普通用户
$env:VSVSN_TEST_VIEWER_PASS = "<普通用户密码>"  # 可选
python tests\run_verify.py
```

退出码 `0` 表示全部通过；报告写到 `docs\walk\verify-report.json`。

可选环境变量：`VSVSN_TEST_UPSTREAM`（默认 `127.0.0.1:80`）、`VSVSN_TEST_SHOTS`（截图目录）。

## 覆盖范围（47 项）

| 组 | 检查 |
|---|---|
| 角色 | 管理员身份、普通账户可登录、普通账户有个人中心 |
| 界面 | 9 个视图加载，控制台 0 错误 |
| 建库 | 从模板建库、新仓库带权限配置（模板 authz 继承） |
| 复制 | 界面复制仓库 |
| 删除/恢复 | 删除进回收站、回收站恢复 |
| 授权 | 单库规则写入、批量授权接口 |
| 运维 | 异步校验任务完成（轮询 job） |
| 审计 | 按操作者筛选 |
| 改密 | 新密码生效、旧密码被拒 |
| 权限边界 | 普通用户无删除按钮、无权访问审计接口 |

## 说明

`proxy.py` 是**测试专用**的反向代理：把请求转发到本机 Apache，并注入 Basic 凭据，
这样无头浏览器不需要处理登录弹窗。它只监听 `127.0.0.1`，不会部署到生产，
测试结束后进程会随脚本退出（如需手动清理：`Get-Process python | Stop-Process`）。

## 只跑视图冒烟

```powershell
python tests\walk_views.py http://127.0.0.1:<代理端口> admin 9400
```

会用 `proxy.py` 之外的方式逐个视图截图并汇总前端错误——一般用 `run_verify.py` 即可。

## 发布前 UX 门槛（v84 起强制）

```powershell
python tests\ux_gate.py     # 17 项，真实浏览器；自动起隔离实验室，不碰生产
```

- `tests/uxlab.py`：隔离验收实验室（源码控制台 + 临时数据目录 + 示例仓库副本 +
  无头 Edge）。示例仓库来自 `D:\SVNRepo` 的副本（`proj-pdf`/`agent_skill`/
  `BLDCSoftPublicLibrary`/`demo-app`），写操作只落在临时目录；另提供
  `prod_browser()` 用于生产**只读**巡检（`http://192.0.2.11`，Basic）。
- `ux_gate.py` 覆盖：命令面板过滤/全页面覆盖/联机仓库搜索、侧栏跟随、预览入视口、
  筛选空状态、目录进 URL、刷新保持、返回列表保留排序、弹窗焦点陷阱、普通账号
  管理页拦截、390 窄屏文件名可见。报告写 `docs/walk/ux-gate.json`。
- 完整发布验收还要按 `AGENTS.md` 的“发布门槛”安排 ≥4 个视角的普通用户验收，
  报告放 `docs/walk/ux-*.md`。

## 回归测试是发布必要项（v84 起）

正式发布必须跑总入口，任一套件失败都不能出包：

```powershell
python tests\run_release_checks.py --with-smoke --with-preview-live
```

包含：

| 测试 | 覆盖 | 数量 |
| --- | --- | --- |
| `ux_gate.py` | 命令面板、预览、目录 URL、弹窗焦点、skip-link、审计筛选/翻页、普通账号边界 | 30 |
| `test_preview_regressions.py` | 大 PDF 阈值、下载回退名、二进制差异中文化 | 16 |
| `test_ui_release_guards.py` | 术语统一、skip-link、关键交互入口、角色守卫、窄屏 CSS | 18 |
| `test_access_audit_decode.py` | `%XX`/`\xHH`/action 解码与历史回填 | 25 |
| `test_disabled_account_delete.py` | 停用账号删除/存档恢复（真实控制台） | 11 |
| `test_*.py`（preview/office/highlight/…） | 既有单元测试 | 全过 |
| `nativeshell_smoke.py`（`--with-smoke`） | 源码 SPA + 真后端 37 项 | 37 |
| `preview_live.py`（`--with-preview-live`） | NativeShell 预览链路 | 11 |

**修 bug 的提交必须带回归测试**：新增 `tests/test_*.py` 或在既有测试里加断言，
并登记进 `run_release_checks.py`；没有测试的修复不算完成。

## 模拟生产包验收（发布必跑）

```powershell
# 后台起模拟生产（铺开包 + token/身份头/CSP，无需管理员）
python tests\sim_production.py --package "C:\vsadmin-package\vsadmin"
# 另开窗口验收包产物
python tests\sim_prod_smoke.py          # 20 项：包一致性/鉴权/审计解码/SPA/预览/窄屏
python tests\run_release_checks.py --with-sim-prod   # 并入总入口
```

`tests/sim_production.py` 把 `C:\vsadmin-package\vsadmin` 按安装器目录结构铺到临时目录，
以 `DIRECT_MODE=0` + `console-token.txt` + `X-Remote-User` + 生产 CSP 提供服务（端口 8210），
连接信息写 `%TEMP%\vsadmin-sim.json`；`uxlab.sim_browser()/sim_shot()` 可直接连。
它测的是**包产物**，与 `ux_gate.py`（源码）互补；真实生产安装仍由管理员执行，agent 只读验收。
