# 提交前置拦截策略说明（precommit-policy）

策略文件：`D:\VSAdminData\hooks\precommit-policy.json`（安装器从
`deploy/precommit-policy.sample.json` 复制，或保留已有文件并只更新 `mode`/`python`/`message_cli`）。
JSON 不支持注释，本文件解释每个字段。

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `mode` | `warn` | `warn`=只警告放行；`block`=命中阻断。安装命令 `-Mode` 会改写此项。 |
| `max_files_scanned` | 200 | 单次提交最多逐文件检查多少个文件；超出只警告放行。 |
| `max_seconds` | 1.8 | 守卫整体耗时上限；超出后的剩余文件只警告放行。 |
| `message.enabled` / `message.severity` | true / block | 消息质量：空、<4 字、占位词、纯数字、无实义、重复字符、空泛动作 → 命中记 violation；severity 决定它属于 block 还是 warn。 |
| `file_size_mb.block_above` / `warn_above` | 50 / 20 | 单文件大小阈值（MB）。 |
| `forbidden_extensions` | `.tmp/.log/.bak/.db/.exe/.dll/.pdb/.obj` | 任何仓都禁止的扩展名（命中 block）。 |
| `forbidden_names` | `Thumbs.db` | 任何仓都禁止的文件名。 |
| `forbidden_paths` | `__pycache__/`、`/.vs/`、`/obj/`、`/.git/`、`_tmp` | 任何仓都禁止的路径片段。 |
| `repo_type.product_pattern` | `^26\d{3}_` | **仓类型判定写死**：仓库名匹配该正则 = 产品仓（允许 `bin/`、`生产HEX/`、`*.hex` 等发布产物）；不匹配 = 代码/资料仓。 |
| `repo_type.code_forbidden_paths` | `bin/`、`/obj/`、`/Debug/`、`/Release/` | 仅代码/资料仓禁止的路径。 |
| `repo_type.code_forbidden_extensions` | `.dll/.pdb/.exe/.obj/.map` | 仅代码/资料仓禁止的扩展名。 |
| `audit.jsonl` | `logs/precommit-audit.jsonl` | 审计文件（相对数据目录）；控制台「提交卫生」页只读展示。 |
| `python` | `C:\Program Files\Python312\python.exe` | 调用 `backend/precommit_message.py` 用（复用 commit_quality 规则）。 |
| `message_cli` | 安装器写入 hooks 目录副本路径 | 消息检查脚本路径。 |

## 失败与性能

- 守卫任何内部异常（策略 JSON 损坏、svnlook 失败、python 不可用、编码异常）→
  记 `action=fail-open` 审计并 **exit 0 放行**；只有“策略命中且 mode=block”才 exit 1。
- 一次 `svnlook log` + 一次 `svnlook changed` + 每文件一次 `svnlook filesize`；文件多时用
  `max_files_scanned`/`max_seconds` 保护，保证单次 <2 s。

## 安装/回滚（由用户执行，本版不在生产批量安装）

```powershell
# 预演（不改任何文件）
powershell -ExecutionPolicy Bypass -File deploy\install-precommit-hook.ps1 `
  -ReposRoot D:\SVNRepo -Repos "26218_xxx" -Mode warn -DataDir D:\VSAdminData -DryRun

# 安装到指定测试仓（默认 warn）
powershell -ExecutionPolicy Bypass -File deploy\install-precommit-hook.ps1 `
  -ReposRoot D:\SVNRepo -Repos "26218_xxx" -Mode warn -DataDir D:\VSAdminData

# 卸载并还原旧钩子
powershell -ExecutionPolicy Bypass -File deploy\install-precommit-hook.ps1 `
  -ReposRoot D:\SVNRepo -Repos "26218_xxx" -Uninstall -DataDir D:\VSAdminData
```

- 安装前把原有 `pre-commit.cmd`/`.bat` 备份为 `.bak-<时间戳>`，卸载时还原最新备份。
- 新仓库的钩子来自仓库模板 `D:\模板仓库\00000仓库模板-*`：若希望以后新建仓自动带守卫，
  把同样的 wrapper 写入这些模板仓的 `hooks\pre-commit.cmd`（命令同上，`-ReposRoot D:\模板仓库 -All`），
  本版不自动执行。
- 生产建议：先 `-Mode warn` 对候选仓装一周，看「提交卫生 → 提交前置拦截」审计与误报，
  再对产品仓/代码仓分别决定是否 `block`。
