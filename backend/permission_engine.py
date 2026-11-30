"""权限变更预览引擎（rc21）：纯函数、只读、可单测。

输入是 VisualSVN 的 authz 规则（`backend/vs.py::parse_authz` 的返回结构，不重复实现解析），
输出某账户「现在/改后」在仓库各路径上的生效权限矩阵与 diff。本模块**不读文件、不写 authz、
不碰数据库**；采集与限流由 app 层负责。

生效规则（用户裁决口径，写进 docs/permission-diff-design.md）：
1. 路径匹配：section 为 `/` 或当前路径本身/祖先（`/a` 命中 `/a/b`），从根到叶子（越近越优先）；
2. 每个 section 内先取最具体的条目：显式账户 > 组 > `*`；
3. 空值 `""` 表示 **继承**（VisualSVN UI 的 Inherit；验收机真实 authz 有 258 条空值），
   本 section 不产生决定，继续看更近/更远的 section；
4. 显式 `none` 是拒绝：在同一 section 内拒绝优先于组允许；更近 section 的决定覆盖祖先；
5. `*` 只在没有账户/组条目时参与，不覆盖显式允许或拒绝。
"""
from __future__ import annotations

from copy import deepcopy

ACCESS_RANK = {"none": 0, "r": 1, "rw": 2}
OUTPUT_ACCESS = {"none": "none", "r": "ro", "rw": "rw"}
INHERIT = "inherit"


def normalize_value(value) -> str:
    """把 authz 值归一成 rw/r/none/inherit；未知值与空值都按继承处理。"""
    text = str(value if value is not None else "").strip().lower()
    if text in ("", INHERIT):
        return INHERIT
    if text in ("rw", "readwrite"):
        return "rw"
    if text in ("r", "read"):
        return "r"
    if text == "none":
        return "none"
    return INHERIT


def _matching_sections(sections: dict, path: str) -> list[str]:
    matched = []
    for section in sections:
        if not isinstance(section, str):
            continue
        base = section.rstrip("/") or "/"
        if section == "/" or path == section or path.startswith(base + "/"):
            matched.append(section)
    matched.sort(key=lambda item: (len(item), item))
    return matched


def _section_decision(rules: dict, user: str, groups: list[str]):
    """返回 (level, key, value) 或 None（本 section 无决定，继承）。"""
    if user and user in rules:
        value = normalize_value(rules.get(user))
        if value != INHERIT:
            return "user", user, value
        return None
    hits = []
    for group in groups:
        key = "@" + group
        if key in rules:
            value = normalize_value(rules.get(key))
            if value != INHERIT:
                hits.append((key, value))
    if hits:
        denied = [item for item in hits if item[1] == "none"]
        if denied:
            return "group", denied[0][0], "none"
        best = max(hits, key=lambda item: ACCESS_RANK.get(item[1], 0))
        return "group", best[0], best[1]
    if "*" in rules:
        value = normalize_value(rules.get("*"))
        if value != INHERIT:
            return "wildcard", "*", value
    return None


def resolve_access(sections: dict, user: str = "", groups: list[str] | None = None,
                   path: str = "/") -> dict:
    """某账户在某 repo 某路径的生效权限。

    返回 ``{"access": "rw|ro|none", "raw": "rw|r|none", "level": "user|group|wildcard|inherit",
    "section": "...", "key": "..."}``；``level=inherit`` 表示没有任何显式规则命中。
    """
    groups = [str(item) for item in (groups or []) if item]
    access = "none"
    level, section, key = "inherit", "", ""
    for candidate in _matching_sections(sections or {}, path):
        decision = _section_decision((sections or {}).get(candidate) or {}, user, groups)
        if decision is None:
            continue
        level, key, access = decision
        section = candidate
    return {"access": OUTPUT_ACCESS.get(access, "none"), "raw": access,
            "level": level, "section": section, "key": key}


def section_paths(sections: dict, limit: int = 500) -> list[str]:
    paths = [path for path in (sections or {}) if isinstance(path, str)]
    paths.sort(key=lambda item: (item != "/", len(item), item))
    return paths[:max(1, int(limit))]


def build_matrix(repo_sections: dict, repo: str, user: str, groups: list[str],
                 paths: list[str] | None = None, path_limit: int = 500) -> dict:
    """单仓矩阵：``{"repo","paths":[{"path","access","level","section","key"}]}``。"""
    sections = repo_sections or {}
    wanted = paths if paths is not None else section_paths(sections, path_limit)
    rows = []
    for path in wanted:
        resolved = resolve_access(sections, user, groups, path)
        rows.append({"path": path, **resolved})
    return {"repo": repo, "paths": rows}


def build_matrix_multi(repo_sections_map: dict, user: str, groups: list[str],
                       repos: list[str] | None = None, path_limit: int = 500) -> list[dict]:
    names = repos if repos is not None else list(repo_sections_map)
    return [build_matrix((repo_sections_map or {}).get(name) or {}, name, user, groups,
                         path_limit=path_limit)
            for name in names]


def _row_map(matrix: list[dict]) -> dict[tuple[str, str], dict]:
    rows = {}
    for repo in matrix:
        for item in repo.get("paths") or []:
            rows[(repo["repo"], item["path"])] = item
    return rows


DIFF_ORDER = ("added", "removed", "upgraded", "downgraded", "unchanged")


def diff_matrices(before: list[dict], after: list[dict]) -> dict:
    """对比两份矩阵：新增可访问 / 移除 / 升降级 / 无变化（折叠用）。"""
    before_map = _row_map(before)
    after_map = _row_map(after)
    keys = list(before_map) + [key for key in after_map if key not in before_map]
    items = {name: [] for name in DIFF_ORDER}
    for key in keys:
        repo, path = key
        old = before_map.get(key) or {"access": "none", "level": "inherit", "section": "", "key": ""}
        new = after_map.get(key) or {"access": "none", "level": "inherit", "section": "", "key": ""}
        old_rank = ACCESS_RANK.get({"ro": "r", "rw": "rw", "none": "none"}[old["access"]], 0)
        new_rank = ACCESS_RANK.get({"ro": "r", "rw": "rw", "none": "none"}[new["access"]], 0)
        if old_rank == new_rank and old["access"] == new["access"]:
            kind = "unchanged"
        elif old_rank == 0 and new_rank > 0:
            kind = "added"
        elif old_rank > 0 and new_rank == 0:
            kind = "removed"
        elif new_rank > old_rank:
            kind = "upgraded"
        else:
            kind = "downgraded"
        items[kind].append({
            "repo": repo, "path": path,
            "before": old["access"], "after": new["access"],
            "before_level": old.get("level", "inherit"),
            "after_level": new.get("level", "inherit"),
            "after_section": new.get("section", ""),
            "after_key": new.get("key", ""),
        })
    stats = {
        "repos": len({item["repo"] for kind in DIFF_ORDER[:4] for item in items[kind]}),
        "paths": sum(len(items[kind]) for kind in DIFF_ORDER[:4]),
        "added": len(items["added"]), "removed": len(items["removed"]),
        "upgraded": len(items["upgraded"]), "downgraded": len(items["downgraded"]),
        "unchanged": len(items["unchanged"]),
    }
    return {"items": items, "stats": stats}


def apply_changes(repo_sections_map: dict, grants: list[dict] | None = None,
                  revokes: list[dict] | None = None,
                  default_target: str = "") -> dict:
    """在内存副本上应用拟变更（不写文件）；空值目标抛 ValueError。

    grant:  ``{"repo","path","target"(可选),"access":"rw|r|none"}``
    revoke: ``{"repo","path","target"(可选)}`` —— 删除该条目（等价恢复继承）
    """
    result = deepcopy(repo_sections_map or {})
    for grant in grants or []:
        repo = str(grant.get("repo") or "").strip()
        path = str(grant.get("path") or "/").strip() or "/"
        target = str(grant.get("target") or default_target).strip()
        access = str(grant.get("access") or "").strip().lower()
        if not repo or not target:
            raise ValueError("grant 缺少 repo 或 target")
        if access not in ("rw", "r", "none", "readwrite", "read"):
            raise ValueError("grant.access 只能是 rw/r/none")
        access = {"readwrite": "rw", "read": "r"}.get(access, access)
        result.setdefault(repo, {}).setdefault(path, {})[target] = access
    for revoke in revokes or []:
        repo = str(revoke.get("repo") or "").strip()
        path = str(revoke.get("path") or "/").strip() or "/"
        target = str(revoke.get("target") or default_target).strip()
        if not repo or not target:
            raise ValueError("revoke 缺少 repo 或 target")
        rules = result.get(repo, {}).get(path)
        if rules and target in rules:
            rules[target] = ""
    return result
