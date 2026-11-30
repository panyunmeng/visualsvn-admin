# svn:log 改写钩子（pre-revprop-change）安装与风险

> 用途：允许管理员通过控制台/客户端改写历史提交说明（核销「日志质量」低分），
> 同时把每次改写记进审计。**生产安装由用户执行**，本仓库只提供脚本、守卫与测试。

## 1. 组件

| 文件 | 作用 |
| --- | --- |
| `deploy/install-revprop-hook.ps1` | 管理员运行：定位仓库 hooks 目录、备份已有钩子、写 `.cmd` 转发守卫、自检 4 种情况 |
| `deploy/revprop-guard.ps1` | 钩子守卫（fail-closed）：只放行 `svn:log` + 管理员组成员；写 JSONL 审计；尽力 POST 控制台 |
| `POST /admin/api/audit/revprop` | 守卫尽力上报的审计落库接口（失败不阻断，钩子不能把管理员卡住） |

## 2. 安装（生产机，管理员 PowerShell）

```powershell
# 先看计划（只打印，不写文件）
pwsh -File deploy\install-revprop-hook.ps1 -ReposRoot D:\SVNRepo -DryRun

# 正式安装 + 自检（自检含 4 种情况：合法管理员放行 / 非管理员拒绝 / 非 svn:log 拒绝 / 异常拒绝）
pwsh -File deploy\install-revprop-hook.ps1 -ReposRoot D:\SVNRepo -DataDir D:\VSAdminData
```

- 每个仓库 `<repo>\hooks\pre-revprop-change.cmd` 转发到同目录 `revprop-guard.ps1`；
- 已存在的 `pre-revprop-change.*` 先改名 `.bak-<时间戳>` 备份；
- `-HooksRoot` 可指定 VisualSVN 全局 hooks 目录（多仓库共用）；
- `-DryRun` 退出码 2（计划可执行），正式安装成功退出码 0，任一步失败退出码 1；
- 两个 `.ps1` 均 UTF-8 BOM；`.cmd` 为 CRLF + ASCII（不含中文）。

## 3. 守卫规则（fail-closed）

1. 只允许 `PropName=svn:log`；`svn:author`/`svn:date` 等一律拒绝；
2. 改写者必须是管理员组成员（默认 `Administrators`，`-AdminGroup` 可配）；
3. 审计 JSON lines 追加到 `<DataDir>\logs\revprop-audit.log`：时间、仓库、修订号、作者、动作、
   旧/新日志 SHA-256、新日志长度；同时尽力 POST `http://127.0.0.1:8099/admin/api/audit/revprop`
   （失败只写 stderr，不阻断放行）；
4. 自身异常（读 stdin 失败、超长、组判定异常）→ 拒绝并输出中文原因。

## 4. 回滚

1. 删除各仓库 `hooks\pre-revprop-change.cmd` 与 `hooks\revprop-guard.ps1`；
2. 把 `pre-revprop-change.*.bak-<时间戳>` 改回原名；
3. 若只想临时停用：把 `.cmd` 改名即可（SVN 找不到钩子会自动拒绝改日志，仍可读）。

## 5. 风险说明

- **钩子只能审计、不能阻止**：管理员仍可直接用 TortoiseSVN/`svn propset --revprop` 改写
  `svn:log`，钩子只能保证「谁改的、旧/新内容的哈希」被记录；
- 因此**改写后必须重判**：控制台在改日志后重新跑一次质量判定/代码卫生扫描，核销才可信；
- 改写历史日志会引入「静默篡改」可能，属高风险操作，需用户单独授权后再在每台生产机执行；
- 未安装钩子时，页面「申请核销」按钮不提供，后端返回「该仓库未开启日志修改权限」提示；
- **钩子只对未来新提交生效**：30 天窗口内的历史提交不做 revprop 改写，历史记录只读展示。

## 6. 测试

`tests/test_deploy_scripts.py` 覆盖：两个脚本 BOM/param/退出码、守卫 4 种模拟参数行为、
审计日志写入且不含密钥。
