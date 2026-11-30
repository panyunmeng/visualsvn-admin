"""rc21 权限变更预览回归：生效权限语义、diff、影响统计、API 只读保证。

用验收机真实 authz 副本 `tests/fixtures/svnauthz-sample.ini`（22 个 section、
13 条空值/继承规则）与 `groups-sample.conf`（12 个组）做语义与 API 断言；同时锁定
rc21 修复的旧缺陷：`@engineer=`（空值=继承）不应把父 section 的允许覆盖成 none。

Run:  python tests\\test_permission_diff.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-perm-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

FIXTURES = Path(__file__).resolve().parent / "fixtures"
AUTHZ_FIXTURE = (FIXTURES / "svnauthz-sample.ini").read_text(encoding="utf-8")
GROUPS_FIXTURE = (FIXTURES / "groups-sample.conf").read_text(encoding="utf-8")

import app as app_module  # noqa: E402
import permission_engine as engine  # noqa: E402
import vs  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


def parse_groups(text: str) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("["):
            continue
        if "=" in line:
            name, members = line.split("=", 1)
            groups[name.strip()] = [item.strip() for item in members.split(",") if item.strip()]
    return groups


def groups_of(user: str, groups: dict[str, list[str]]) -> list[str]:
    return [name for name, members in groups.items() if user in members]


def test_engine_real_authz() -> None:
    sections = vs.parse_authz(AUTHZ_FIXTURE)
    groups = parse_groups(GROUPS_FIXTURE)
    empty_values = sum(1 for rules in sections.values() for value in rules.values()
                       if str(value).strip() == "")
    check("真实 authz：22 个 section、13 条空值（继承）规则",
          len(sections) == 22 and empty_values == 13,
          {"sections": len(sections), "empty": empty_values})
    panyu = groups_of("admin", groups)
    check("admin 组归属包含 administrator/hardware",
          "administrator" in panyu and "hardware" in panyu, panyu)
    cases = [
        ("/", "rw", "@administrator"),
        ("/2.硬件设计", "rw", "@administrator"),
        ("/4.软件设计", "rw", "@administrator"),
        ("/5.方案设计-工程师", "rw", "@hardware"),
        ("/5.方案设计-工程师/1.硬件设计-工程师", "rw", "@hardware"),
    ]
    for path, access, key in cases:
        result = engine.resolve_access(sections, "admin", panyu, path)
        check("真实 authz：%s -> %s（%s）" % (path, access, key),
              result["access"] == access and result["key"] == key, result)

    engineer = groups_of("alice", groups)
    result = engine.resolve_access(sections, "alice", engineer, "/")
    check("真实 authz：engineer 在仓库根只读", result["access"] == "ro"
          and result["key"] == "@engineer", result)
    # rc21 修复回归：子 section 的 @engineer=（继承）必须继承父 section 的 r，
    # 旧实现合并 section 后取 max 会把它算成 none。
    for path in ("/2.硬件设计", "/4.软件设计"):
        result = engine.resolve_access(sections, "alice", engineer, path)
        check("空值=继承：engineer 在 %s 继承根只读" % path,
              result["access"] == "ro" and result["section"] == "/", result)
        fixed = vs.effective_access(sections, "alice", groups, path)
        check("vs.effective_access 同步修复（%s）" % path, fixed == "read", fixed)
    result = engine.resolve_access(sections, "alice", engineer,
                                   "/5.方案设计-工程师/1.硬件设计-工程师")
    check("真实 authz：更近 section 覆盖祖先（engineer 读写）",
          result["access"] == "rw" and result["section"].startswith("/5."), result)
    wildcard_user = engine.resolve_access(
        sections, "not-in-any-group", [], "/5.方案设计-工程师/2.软件设计-工程师/1.软件设计流程图")
    check("通配 * 参与（无组账户得到只读）",
          wildcard_user["access"] == "ro" and wildcard_user["level"] == "wildcard",
          wildcard_user)


def test_engine_synthetic() -> None:
    check("显式 none 拒绝优先于祖先允许",
          engine.resolve_access({"/": {"*": "rw"}, "/secret": {"alice": "none"}},
                                "alice", [], "/secret")["access"] == "none")
    check("同 section 组拒绝优先于组允许",
          engine.resolve_access({"/x": {"@g": "none", "@h": "rw"}},
                                "alice", ["g", "h"], "/x")["access"] == "none")
    check("显式账户规则优先于组规则",
          engine.resolve_access({"/": {"@g": "r", "alice": "rw"}},
                                "alice", ["g"], "/")["access"] == "rw")
    check("组规则优先于通配",
          engine.resolve_access({"/": {"*": "rw", "@g": "r"}},
                                "alice", ["g"], "/")["access"] == "ro")
    check("更近 section 覆盖祖先（降级）",
          engine.resolve_access({"/": {"*": "rw"}, "/a": {"*": "r"}},
                                "bob", [], "/a/b")["access"] == "ro")
    check("显式账户空值=继承，不阻断祖先组规则",
          engine.resolve_access({"/": {"@g": "rw"}, "/a": {"alice": ""}},
                                "alice", ["g"], "/a")["access"] == "rw")
    check("空 section 路径不命中",
          engine.resolve_access({"/a": {"*": "rw"}}, "bob", [], "/b")["access"] == "none")
    before = [{"repo": "r1", "paths": [{"path": "/", "access": "none", "level": "inherit",
                                        "section": "", "key": ""}]}]
    after = [{"repo": "r1", "paths": [{"path": "/", "access": "rw", "level": "user",
                                       "section": "/", "key": "alice"}]}]
    diff = engine.diff_matrices(before, after)
    check("diff 分类：none -> rw 记为新增", diff["stats"]["added"] == 1
          and diff["items"]["added"][0]["after"] == "rw", diff["stats"])
    after2 = [{"repo": "r1", "paths": [{"path": "/", "access": "ro", "level": "group",
                                        "section": "/", "key": "@g"}]}]
    diff2 = engine.diff_matrices(after, after2)
    check("diff 分类：rw -> ro 记为降低", diff2["stats"]["downgraded"] == 1, diff2["stats"])
    changed = engine.apply_changes(
        {"r1": {"/": {"alice": "rw"}}},
        grants=[{"repo": "r1", "path": "/x", "target": "@g", "access": "r"}],
        revokes=[{"repo": "r1", "path": "/", "target": "alice"}])
    check("apply_changes 只在内存副本上变更",
          changed["r1"]["/x"]["@g"] == "r" and changed["r1"]["/"]["alice"] == "", changed)


def test_api() -> None:
    def make_repo(name: str, authz: str) -> None:
        folder = ROOT / name
        (folder / "conf").mkdir(parents=True, exist_ok=True)
        (folder / "format").write_text("5\n", encoding="ascii")
        (folder / "conf" / "VisualSVN-SvnAuthz.ini").write_text(authz, encoding="utf-8")

    make_repo("alpha", AUTHZ_FIXTURE)
    make_repo("beta", "[/]\n@administrator=rw\n@engineer=r\n")
    (ROOT / "groups.conf").write_text(GROUPS_FIXTURE, encoding="utf-8")
    vs.invalidate()
    vs._build_authz_snapshot()
    import store as _store

    _store.init()
    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    matrix = client.get("/admin/api/accounts/alice/effective-permissions",
                        headers=admin)
    payload = matrix.get_json() or {}
    check("账户生效权限矩阵 200", matrix.status_code == 200 and payload.get("ok") is True,
          matrix.status_code)
    check("矩阵含 alpha/beta 两仓且未截断",
          payload.get("computed_repos") == 2 and payload.get("truncated") is False,
          {"repos": payload.get("computed_repos")})
    check("矩阵口径包含空值继承说明", "空值=继承" in str(payload.get("semantics")), payload.get("semantics"))
    check("普通账户不能查他人生效权限（403）",
          client.get("/admin/api/accounts/alice/effective-permissions",
                     headers=viewer).status_code == 403)
    check("组级矩阵返回成员数",
          (client.get("/admin/api/groups/engineer/effective-permissions",
                      headers=admin).get_json() or {}).get("members"))

    authz_path = ROOT / "alpha" / "conf" / "VisualSVN-SvnAuthz.ini"
    before_bytes = authz_path.read_bytes()
    preview = client.post("/admin/api/accounts/alice/permission-preview", headers=admin,
                          json={"grants": [{"repo": "alpha", "path": "/1.立项",
                                            "access": "rw"}]})
    diff_payload = preview.get_json() or {}
    check("拟变更预览 200 且只读标记", preview.status_code == 200
          and diff_payload.get("readonly") is True, preview.status_code)
    check("预览产生权限提升 diff",
          (diff_payload.get("diff") or {}).get("stats", {}).get("upgraded", 0) >= 1,
          (diff_payload.get("diff") or {}).get("stats"))
    check("预览不写 authz（文件字节不变）", authz_path.read_bytes() == before_bytes)
    check("预览返回影响统计字段",
          "other_accounts" in (diff_payload.get("impact") or {}), diff_payload.get("impact"))
    check("预览未知账户被拒",
          client.post("/admin/api/accounts/alice/permission-preview", headers=admin,
                      json={"grants": [{"repo": "alpha", "path": "/",
                                        "target": "no-such-user", "access": "r"}]
                            }).status_code == 404)
    check("普通账户不能调用他人预览（403）",
          client.post("/admin/api/accounts/alice/permission-preview", headers=viewer,
                      json={"grants": []}).status_code == 403)
    group_preview = client.post("/admin/api/groups/engineer/permission-preview",
                                headers=admin, json={
                                    "grants": [{"repo": "beta", "path": "/", "access": "rw"}]})
    group_payload = group_preview.get_json() or {}
    check("组级预览返回升级 diff",
          group_preview.status_code == 200
          and (group_payload.get("diff") or {}).get("stats", {}).get("upgraded", 0) >= 1,
          group_payload.get("diff", {}).get("stats"))

    # 截断：limit 调小后应标记 truncated 且只算 1 个仓
    original_limit = app_module.PERMISSION_PREVIEW_REPO_LIMIT
    app_module.PERMISSION_PREVIEW_REPO_LIMIT = 1
    try:
        limited = client.get("/admin/api/accounts/alice/effective-permissions",
                             headers=admin).get_json() or {}
    finally:
        app_module.PERMISSION_PREVIEW_REPO_LIMIT = original_limit
    check("200 仓上限：超限时标记 truncated 并只算上限数量",
          limited.get("truncated") is True and limited.get("computed_repos") == 1,
          {"truncated": limited.get("truncated"),
           "computed": limited.get("computed_repos")})


def main() -> int:
    test_engine_real_authz()
    test_engine_synthetic()
    test_api()
    shutil.rmtree(ROOT, ignore_errors=True)
    failed = [name for name, ok, _detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS  " if ok else "FAIL  ") + name +
              (("  [" + str(detail)[:260] + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
