# 权限变更预览与 diff 设计（rc21）

> 目标：管理员改权限前能看清「他现在能访问什么、改完变成什么」。**只读预览**：不落库、
> 不写 authz、没有“一键应用”；正式变更仍走现有授权流程。引擎是纯函数，可单测。

## 一、现有解析入口（复用，不重写）

| 位置 | 返回结构 | 本次用途 |
| --- | --- | --- |
| `backend/vs.py::parse_authz` | `{section_path: {account: value}}`，value 原样（`rw`/`r`/`none`/`""`） | 规则来源 |
| `backend/vs.py::read_authz` / `authz_sections` | 单仓 authz 文本 / 带快照缓存解析结果 | 采集（只读） |
| `backend/groups.py::list_groups` | `[{name, members:[...]}]` | 账户→组归属 |
| `backend/vs.py::effective_access`（本次修改） | `readwrite/read/none` | 可见性沿用；改为新语义 |
| `backend/app.py::_simulate_access` | 单仓单路径 + 命中来源 | 已有单点模拟，保留不动 |

新增 `backend/permission_engine.py`（纯函数）：`resolve_access` / `build_matrix(_multi)` /
`diff_matrices` / `apply_changes`；不读文件、不写库、不引用 app。

## 二、生效权限算法（依据与口径）

输入：某仓 `sections`、账户 `user`、其组集合、目标路径。按用户裁决口径：

1. **路径匹配**：section 为 `/` 或目标路径本身/祖先（`/a` 命中 `/a/b`）；从根到叶子排序。
2. **section 内优先级**：显式账户 > 组 > 通配 `*`。
3. **空值 = 继承**：VisualSVN 写出的空值（验收机真实 authz 共 258 条）表示 Inherit，
   本 section 不产生决定，沿用祖先结果。
4. **显式拒绝优先**：值为 `none` 是拒绝；同 section 内任一匹配组为 `none` 时拒绝优先于
   组允许；更近 section 的显式拒绝覆盖祖先允许。
5. **最近匹配**：越近的 section（路径越长）的决定覆盖祖先。
6. 未知值按继承处理（不放大权限）。

### 二.1 旧缺陷与修复（实测）

旧 `vs.effective_access` 先把匹配 section 的规则 `dict.update` 合并、再取最大 rank：
子 section 的 `@engineer=`（空值=继承）会把父 section 的 `@engineer=r` 覆盖成空，随后
rank=0 跳过 → 结果 `none`。用验收机真实授权副本
`tests/fixtures/svnauthz-sample.ini` 复现：`alice`（engineer 组）在
`/2.硬件设计`、`/4.软件设计` 旧实现返回 none，正确应为继承根 section 的只读。
**已修**：`vs.effective_access` 改用引擎语义，并补回归断言（`tests/test_permission_diff.py`）；
`vs.best_access` 也显式把空值当继承（不再依赖 rank=0 的偶然行为）。

> 取舍：preview 与可见性统一到新语义，避免“预览说能读、页面说看不到”的分裂；
> 组内多规则取最宽松（`none` 除外，拒绝优先），与 SVN/VisualSVN 的组叠加行为一致。

## 三、接口约定（均只读）

1. `GET /admin/api/accounts/<name>/effective-permissions?repo=`
   → `{account, groups, repos:[{repo, paths:[{path, access:rw|ro|none, level, section, key}]}],
   total_repos, computed_repos, truncated, limit=200, path_limit=200, semantics}`
2. `POST /admin/api/accounts/<name>/permission-preview`
   body `{grants:[{repo,path,target?,access:rw|r|none}], revokes:[{repo,path,target?}]}`
   → `{readonly:true, before, after, diff:{items:{added,removed,upgraded,downgraded,unchanged},
   stats:{repos,paths,added,removed,upgraded,downgraded,unchanged}}, impact:{other_accounts,members}}`
3. `GET /admin/api/groups/<name>/effective-permissions` 与
   `POST /admin/api/groups/<name>/permission-preview`：组级规则矩阵（@组 + 通配，
   不含成员个人规则），变更目标默认 `@组`；同时返回成员列表与影响人数。

权限：仅 `admin/superadmin`；普通账户 403。认证走既有 `require()`。
**无写副作用**：接口不调用 `write_authz/_write_authz_tracked`，测试断言 authz 文件字节不变。

## 四、性能上限

- 单次最多计算 **200 仓**（`PERMISSION_PREVIEW_REPO_LIMIT`），每仓最多 200 条路径
  （`PERMISSION_PREVIEW_PATH_LIMIT`）；超限响应 `truncated=true` 并给出
  `computed_repos/total_repos`；页面提示“已截断”。
- 生产约 1050 仓：页面按仓库懒加载（先算可管理范围前 200 仓，其余用 `repo=` 单仓查询）；
  不允许一次全量扫 1050 仓。
- authz 读取走 `vs.authz_sections` 的既有快照缓存，不逐请求开 1000 个文件。

## 五、影响统计与页面

- diff 三类 + 折叠：新增可访问（绿）、移除可访问（红）、权限升降（黄/蓝）、无变化折叠；
- 影响统计：涉及仓库数、路径数、被影响的其他账户（同组成员，最多 50 人，列出变化路径数）；
- 页面入口：账户列表行「权限预览」、分组行「权限影响预览」→ 抽屉展示“现在”的
  repo×path×access×来源矩阵、拟变更编辑、diff 与影响统计；点「确认变更摘要」弹二次确认
  （只读，提示未写入）；正式保存仍走现有仓库授权流程。
- 组页说明：组矩阵只含 `@组` 与通配规则，成员个人规则不计入（避免给出错觉）。

## 六、测试

- `tests/test_permission_diff.py`：
  - 真实 authz 副本（22 section / 13 条空值）逐路径期望：账户/组/通配/最近覆盖/空值继承；
  - 合成用例：显式 none 优先、账户>组、组>通配、最近 section 降级、apply_changes 内存副本；
  - API：矩阵 200 / 普通账户 403、before/after diff、只读（authz 字节不变）、影响统计、
    200 仓截断标记、组级预览；
- `ux_gate`：账户页打开预览抽屉、矩阵与 diff 渲染、二次确认入口（真浏览器）。
