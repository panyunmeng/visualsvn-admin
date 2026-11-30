# VisualSVN Server 仓库权限控制详解

本文回答三个问题：VisualSVN 的权限存在哪里、运行时怎么判定、我们自己的控制台在哪些地方
与它不一致。结论均有实测或官方文档依据；实测环境为 SVN 1.14.2 的 `svnserve`（与
Apache 的 `mod_authz_svn`、`mod_dav_svn` 共用同一份 `svn_repos_authz_check_access`），
样本取生产仓库导出的真实文件 `tests/fixtures/svnauthz-sample.ini`。

## 一、四层组成

| 层 | 载体 | 说明 |
| --- | --- | --- |
| 认证 | `<仓库根>\htpasswd`（或 Windows 认证的 AD 账号） | Basic 认证；密码是 apr1/SSHA 等哈希 |
| 组 | `<仓库根>\groups.conf` | VisualSVN Manager 维护；规则里以 `@组名` 引用 |
| 路径权限 | 每个仓 `<repo>\conf\VisualSVN-SvnAuthz.ini`（Windows 认证下是 `VisualSVN-WinAuthz.ini`） | VisualSVN 2.6 起改为每仓一个文件；格式是标准 Subversion authz |
| 执行点 | Apache 的 `mod_dav_svn` + `mod_authz_svn` | 每个 HTTP 请求逐路径判定；控制台不参与 SVN 请求链路 |

**没有独立的权限数据库**。控制台（无论 VisualSVN Manager 还是我们的 vsadmin）都只是
这份文件的读写界面；判定永远由 Apache 在请求时完成。因此「页面显示什么」与「客户端
实际拿到什么」是两件事，二者一致性完全取决于控制台是否按同一套算法理解文件。

## 二、文件格式与三种取值

```ini
# 生产仓库导出的真实样本（节选）
[/]
@administrator=rw
@engineer=r
@group1-hard=rw
@group1-soft=rw

[/2.硬件设计]
@administrator=rw
@engineer=
@group1-hard=rw
@group1-soft=r
```

规则行是 `<账户|@组|*> = <值>`，值只有三种合法写法：

| 写法 | 含义 | 合法 |
| --- | --- | --- |
| `rw` | 读写 | 是 |
| `r` | 只读 | 是 |
| 空（`@engineer=`，等号后什么都没有） | **No Access（无权限）** | 是 |
| `none`、`write`、其它任何字符串 | 非法值 | **否**（SVN 1.14 直接报 `Invalid authz configuration`） |

**「继承」不是一种取值，而是「没有这一行」。** VisualSVN Manager 的权限面板给每个
（路径 × 账户/组）三态选择：读写 / 只读 / 无权限，外加一个「继承」态；选继承时
Manager 把该行删掉，选「无权限」时写入空值。所以文件中永远看不到 `inherit` 字样。

## 三、判定算法

对一次请求（仓库 R、路径 P、已认证用户 U）：

```mermaid
flowchart TD
  A[从 P 开始] --> B{P 上有对 U 适用的规则吗<br/>U 本人 / U 在的组 / *}
  B -- 有 --> C[在本节内取最宽：rw > r > 空]
  C --> D[得到结果，停止]
  B -- 没有 --> E{P 已是仓库根?}
  E -- 否 --> F[P 退到父目录] --> B
  E -- 是 --> G[无权限]
```

三条要点：

1. **最近的有规则路径优先**：子目录的规则覆盖父目录，覆盖是「整节」的，不按人拼。
2. **同一节内取并集（最宽松）**：账户本人、其所有组、`*` 的规则一起参与，谁给的权利大
   算谁。空值算 0 权限，但只要同一节里还有一条组规则给了 `r`/`rw`，该用户仍有权限。
3. **没有可适用规则就继续往上找**；一路到根都没有 → 默认无权限（不是默认只读）。

**没有 deny 规则。** 「无权限」不是一个可以压住组授权的拒绝项，它与 Windows ACL 的
Deny 完全不同。VisualSVN 官方文档明确写了这一点，并给出唯一可行的替代办法：要「组里
除了某人都有权限」，必须新建一个不含该人的组去授权，而不是给该人设「无权限」。

## 四、实测证据

样本：真实文件 + 补 `[groups]`（`engineer=alice`、`group1-hard=hard1,both1`、
`group1-soft=soft1,both2`、`administrator=admin1`）。`svn ls` 结果：

| 用户 | 路径 | 该路径规则 | 服务端 | 说明 |
| --- | --- | --- | --- | --- |
| alice | `/` | `@engineer=r` | ALLOW | 对照组 |
| alice | `/1.立项` | `@engineer=r` | ALLOW | 对照组 |
| alice | `/2.硬件设计` | `@engineer=`（空） | **DENY** | 空值 = 无权限，压住根的 `r` |
| alice | `/4.软件设计` | `@engineer=`（空） | **DENY** | 同上 |
| alice | `/5.方案设计…/2.prog（原码）` | `*=`、`@engineer=` 均空 | **DENY** | 父层 `@engineer=rw` 也压住了 |
| both2 | `/2.硬件设计` | `@engineer=`空 + `@group1-soft=r` | ALLOW | 同节并集：组给了 r |
| both1 | `/2.硬件设计` | `@engineer=`空 + `@group1-hard=rw` | ALLOW | 同节并集：组给了 rw |
| hard1 | `/6.生产文件/3.生产HEX` | `@group1-hard=`空、`@group1-soft=rw` | **DENY** | 空值命中本人所在组即为无权限 |
| soft1 | 同上 | `@group1-soft=rw` | ALLOW | — |

第二段实验：把 `@engineer = none` 写入同一个 authz 文件，整份配置立即失效——

```
svn: E220003: Invalid authz configuration
The access mode 'n' in access entry '@engineer' of rule [/7.nonetest] is not valid
```

即：**非法值不是「该用户无权限」，而是整个仓库对所有人不可用**（服务端解析失败）。

## 五、我们控制台的两处偏差

### 偏差 A：把「空值」读成「继承」（偏宽）

`backend/permission_engine.py::normalize_value` 把空值与 `inherit` 都归一为「继承」，
`_section_decision` 遇到它返回 `None` 继续向上找。而真实语义是「本路径无权限，并终止
继承」。用同一批用例对比（服务端 vs 本控制台引擎）：

| 用户/路径 | 服务端 | 本引擎 | 一致性 |
| --- | --- | --- | --- |
| alice `/2.硬件设计` | DENY | 只读 | 偏宽 |
| alice `/3.样品制作` | DENY | 只读 | 偏宽 |
| alice `/4.软件设计` | DENY | 只读 | 偏宽 |
| alice `/5…/2.prog（原码）` | DENY | 读写 | 偏宽 |
| hard1 `/6.生产文件/3.生产HEX` | DENY | 读写 | 偏宽 |
| 其余 7 例 | — | — | 一致 |

影响面：目录树权限展示、`accounts/<name>/effective-permissions`、
`permission-preview` 的改后矩阵、以及任何按 `effective_access` 过滤文件夹的接口——
都会把「实际进不去的目录」显示成可读。不涉及仓库级可见性（仓库根多数是显式规则），
但会误导管理员并把受限目录名暴露给不该看到的人。

`docs/permission-diff-design.md` 里「空值 = VisualSVN 的 Inherit」这条结论是错的；
rc21 那次「修复」（把空值改成继承）方向也反了。

### 偏差 B：把「无权限」写成非法值 `none`（会毁掉整仓权限）

`backend/app.py::api_add_rule` 接受 `access="none"`，原样写入文件：
`account = none`。按上面的实测，这会让整个仓库的 authz 失效（E220003），所有账号
（包括管理员）都访问不了，直到有人手工改回。前端「仓库 → 权限」页的
「禁止 none」选项（`webui/admin/static/app.js:6973`）正是这条路径。

正确写法只有两种：
- 要「本路径无权限」→ 写**空值**（`account =`）；
- 要「恢复继承」→ **删除该行**（`DELETE /access/rules` 已经是这个行为，正确）。

### 修复面（小）

1. `permission_engine.normalize_value`：空值与未知值一律按 `none`（无权限）处理，
   不再当作继承；「继承」只来自「键不存在」。
2. `api_add_rule` / 批量授权：`access == "none"` 时写入空字符串，绝不写 `none`；
   前端文案同步为「无权限（本路径）」。
3. 扫描所有仓 `conf\VisualSVN-SvnAuthz.ini`，把历史 `= none` 行改成空值（回退前必查）。
4. 修正 `docs/permission-diff-design.md` 与相关注释、回归测试（用真实样本做断言）。

## 六、对「回退到 VisualSVN + vsadmin」的影响

权限**数据**是好的：仓库里那份 ini 一直由 VisualSVN 写，值合法；SvnConsole 接管期间
也继续写同一份文件。回退只需重装 VisualSVN、把账号与组文件拷回仓库根。

但控制台**代码**带着上面两处偏差（停更在 rc95）。回退前必须先修 A、B，否则：
页面会把受限目录显示成可读（A）；管理员点一次「禁止」就可能让某个仓全用户不可用（B）。

## 七、复核方法（下次可直接复用）

```powershell
# 1) 任意 Windows 机器：TortoiseSVN 自带 svnserve 即可复现判定
svnadmin create <tmp>\repo
# 2) 把待查的 VisualSVN-SvnAuthz.ini 复制为 authz，并在文件末尾补 [groups] 段
#    （VisualSVN 的组在 groups.conf，svnserve 需要它们写在 authz 内）
# 3) 写 password-db（必须带 [users] 段）、svnserve.conf（db 路径用绝对路径）
svnserve -d -r <tmp> --listen-port 3699
svn ls svn://127.0.0.1:3699/repo/<路径> --username <u> --password <p> --non-interactive
```

两个坑：Windows 的 `svn.exe` 按 ANSI 码页转换命令行参数，中文路径直接传会变成乱码
URL（预先做 UTF-8 百分号编码即可）；`svnserve` 的 password-db 是 INI 格式，缺
`[users]` 段会报 `Authentication failed`。
