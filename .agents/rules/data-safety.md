# 规则：数据安全

## 绝对禁止

1. **删除或重建 `admin.db`**。它包含管理员角色、仓库描述、审计、回收站、账号属性、
   备份索引、提交明细、访问审计。位置：
   `D:\VSAdminData\admin.db`（生产；测试机为 `C:\ProgramData\VisualSVN Server\admin\admin.db`）。
2. `Remove-Item` 指向数据目录（生产 `D:\VSAdminData`，测试机 `C:\ProgramData\VisualSVN Server\admin`）或仓库根（生产 `D:\SVNRepo`、验收 `C:\Repositories`）
   的任何递归删除。除非用户明确要求并已确认目标路径。
3. 把 `admin.db`、`console-token.txt`、备份、dump、`htpasswd`、`groups.conf` 复制进仓库或发布包。
4. 在未确认的情况下执行：删除仓库、清空回收站、恢复备份、改钩子、批量停用账号。
5. 用“空库重建”处理数据库异常；先保留现场（`.corrupt-*`、WAL/SHM）再从备份恢复。

## 安装/升级时的保证

- 数据目录在应用目录之外：`C:\ProgramData\VisualSVN Server\admin`；
  安装器只替换 `C:\ProgramData\VisualSVN Server\vsadmin`。
- 安装前备份到 `D:\VSAdminBackup\<时间戳>\admin.db`（生产；测试机为 `C:\ProgramData\VisualSVN Server\admin-backup\<时间戳>\admin.db`）。
- 安装器读取并比较安装前后的 `admins` / `audit` 行数，减少直接中止。
- `store.init()` 只做 `CREATE TABLE IF NOT EXISTS` 与加列迁移，不 DROP、不清空。
- 自愈只在 `quick_check` 明确损坏时触发，且优先从 `admin-backup\db` 恢复；
  锁/IO 异常会保留原库。

## 恢复

```powershell
# 安装器备份
Copy-Item "C:\ProgramData\VisualSVN Server\admin-backup\<时间戳>\admin.db" `
  "C:\ProgramData\VisualSVN Server\admin\admin.db" -Force
Stop-ScheduledTask -TaskName "VisualSVN Admin Console"
Start-ScheduledTask -TaskName "VisualSVN Admin Console"
```

恢复前先停任务；若存在 `admin.db-wal` / `-shm`，一并移走（不要直接删，改名留证）。

## 敏感信息

- 控制台 token：`data\console-token.txt`，ACL 仅 SYSTEM/Administrators；
- 审计与 htpasswd 含密码哈希，禁止外发；
- 文档、提交信息、发布说明里不写密码；
- 测试账号用临时账号，跑完停用（`tests/nativeshell_smoke.py` 已实现）。
