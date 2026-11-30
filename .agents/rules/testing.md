# 规则：测试

## 命令与基线

```powershell
python C:\vsadmin\tests\nativeshell_smoke.py        # 37/37
python C:\vsadmin\tests\test_visibility_cache.py    # 10/10
python C:\vsadmin\tests\test_config_prefix.py       # 4/4
python C:\vsadmin\tests\test_template_copy.py       # 5/5（需要 svnadmin）
python C:\vsadmin\tests\test_diff_decode.py         # 4/4
python C:\vsadmin\tests\bench_authz.py              # 可选，1000 仓性能对比
```

`nativeshell_smoke.py` 需要：

- 本机 Apache（80）与控制台（8099）正常；
- Edge：`C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe`；
- Python 包 `websocket-client`；
- 管理员账号通过 `VSVSN_TEST_ADMIN_USER` / `VSVSN_TEST_ADMIN_PASS` 指定
  （默认账号可用，但不要写进文档/提交）。

## smoke 测试做了什么

- 在 `127.0.0.1:8123` 启动一个临时静态服务，按安装器的方式托管**源码** SPA：
  `/!/` 重写 index、`/!/static/*` 读源码、`/!/api/*` 反代到真实 Apache（真控制台）；
- 用无头 Edge 跑管理员与普通账号两条链路：
  6 个视图、仓库详情「历史 ↔ 概览」、索引 chip、导出链接、普通账号概览不含统计卡、
  Basic 重新认证挑战；
- 普通账号用临时账号 `smokeviewer`，结束时**停用**，不留可登录账号；
- 不写仓库、不改已安装的 WebUI，只读 API + 创建/停用测试账号。

## 注意

- 不要在**生产**上跑 smoke（会创建临时账号、产生审计记录）。测试机可以。
- 测试会写控制台审计/通知，属预期。
- 跑完 Python 后 `backend/__pycache__` 会被修改（仓库跟踪了字节码），提交前：
  `git checkout -- backend/__pycache__`。
- `test_visibility_cache.py` / `test_config_prefix.py` 只使用临时目录，
  可以随时跑，不依赖 Apache。
- 前端改动至少要跑 smoke；后端权限/可见性改动跑 visibility；配置/前缀改动跑 prefix。
\r

## 发布前 UX 验收（强制，v84 起）

“测试通过”不等于“产品可用”。每次正式发布（打 zip / 上生产）必须完成：

1. 自动化 UX 门槛：`python tests\ux_gate.py`（17 项，真实浏览器 + 隔离实验室），
   与 `nativeshell_smoke.py`、`preview_live.py`、相关 `test_*.py` 一起全过；
2. **≥4 个独立队友/agent** 的普通用户完整验收，视角固定为：导航与信息架构、
   文件浏览与预览、账户/权限/仓库管理、响应式/键盘/可访问性；每人产出
   `docs/walk/ux-<视角>.md`（P0–P3、复现步骤、截图）并提交截图；
3. 真实规模数据在生产**只读**环境补测（`http://svn.example.com`，Basic；容器内
   用 `http://192.0.2.11`）。只做浏览/搜索/翻页/预览/只读 GET，严禁写操作；
   写操作只在 `127.0.0.1` 测试仓库或 `tests/uxlab.py` 隔离实验室做；
4. P0/P1 必须清零，否则在 `docs/release-artifact.md` 写明原因、影响、规避与回退；
   P2/P3 进报告/后续迭代，不得忽略。

`tests/uxlab.py` 是验收助手：从源码起控制台（临时数据目录 + 示例仓库副本 +
`D:\SVNRepo` 的只读副本，ASCII 别名），用无头 Edge 注入身份；另含
`prod_browser()` 生产只读浏览器。不要用生产库当测试库。

## 回归总入口（正式发布必跑，缺一项不能发布）

```powershell
python C:\vsadmin\tests\run_release_checks.py --with-smoke --with-preview-live --with-sim-prod
```

它会依次跑（任一失败即整体失败，报告写 `docs/walk/release-checks.json`）：

- UX 门槛 `ux_gate.py`（30 项真实浏览器）；
- 预览/下载/差异页回归 `test_preview_regressions.py`（16 项）；
- 文案/结构守卫 `test_ui_release_guards.py`（18 项）；
- 访问审计 `\xHH` 解码回归 `test_access_audit_decode.py`（22 项）；
- 停用账号删除回归 `test_disabled_account_delete.py`（11 项，真实起隔离控制台）；
- 既有单元测试：preview/office/highlight/visibility/config/template/diff/commit/
  recycle/login；
- `--with-smoke`：`nativeshell_smoke.py`（37 项，需要 Apache/8099/Edge）；
- `--with-preview-live`：`preview_live.py`（11 项，需要 8100 源码控制台）。

**每个 bug 修复必须带回归测试**：在 `tests/test_*.py` 里新增断言或新增测试文件，
并把新文件登记到 `run_release_checks.py` 的清单里；只改代码不补测试不算修完。

## 模拟生产包验收（tests/sim_production.py）

发布包本身也要验收，不能只测源码：

```powershell
# 1) 先清 staging 重新解压发布包（见 rules/deployment.md）
# 2) 后台起“模拟生产环境”：
python C:\vsadmin\tests\sim_production.py --package "C:\vsadmin-package\vsadmin"
# 3) 另开窗口跑包级验收（会连上面的 8210 harness）：
python C:\vsadmin\tests\sim_prod_smoke.py
```

`sim_production.py` 在用户态按安装器布局铺开包（app/data/repos/templates），用
`DIRECT_MODE=0` + console-token + `X-Remote-User` + 生产 CSP 启动，等价于
“装完后 NativeShell 链路”，不需要管理员/服务；报告 `docs/walk/sim-prod-smoke.json`。
`run_release_checks.py --with-sim-prod` 可把它并入发布回归总入口（需模拟生产已启动）。
