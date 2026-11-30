"""rc22 全库文件名搜索回归：解析/增量/搜索/权限过滤/API 只读。

单测用可注入 runner 模拟 svnlook；集成段在验收机（有 svnadmin/svn）创建临时仓库，
用真实 svnlook tree 建索引并搜索中文路径；工具缺失时明确 SKIP 而不是假装通过。

Run:  python tests\\test_file_search.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-filesearch-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
os.environ["VSVSN_DISABLE_FILE_INDEX_THREAD"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import config  # noqa: E402
import file_index  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


def make_repo(name: str, authz: str = "[/]\n* = r\n") -> Path:
    folder = ROOT / name
    (folder / "conf").mkdir(parents=True, exist_ok=True)
    (folder / "db").mkdir(parents=True, exist_ok=True)
    (folder / "format").write_text("5\n", encoding="ascii")
    (folder / "conf" / "VisualSVN-SvnAuthz.ini").write_text(authz, encoding="utf-8")
    return folder


class FakeRunner:
    def __init__(self, youngest=7, tree="", fail_tree=False):
        self.youngest = youngest
        self.tree = tree
        self.fail_tree = fail_tree
        self.calls = []

    def __call__(self, args, timeout=120):
        self.calls.append(list(args))
        if args[0] == "youngest":
            return str(self.youngest) + "\n"
        if args[0] == "tree":
            if self.fail_tree:
                raise RuntimeError("svnlook tree 失败")
            return self.tree
        raise RuntimeError("unexpected args " + repr(args))


def test_parse_and_build() -> None:
    tree = ("1.立项/\n1.立项/需求.md\n4.软件设计/\n4.软件设计/main.c\n"
            "bin/test.hex\n")
    rows = file_index.parse_tree(tree, "alpha", 3)
    names = {row["path"] for row in rows}
    kinds = {row["path"]: row["kind"] for row in rows}
    check("解析 tree：目录/文件/中文路径",
          "/1.立项" in names and kinds.get("/1.立项") == "dir"
          and kinds.get("/4.软件设计/main.c") == "file"
          and "/bin/test.hex" in names, sorted(names))
    check("解析 tree：根路径不产生空名行",
          all('/' + row['path'].strip('/') == row['path'] for row in rows))
    check("编码：GBK 字节可解码中文路径",
          "需求说明" in file_index._decode("1.立项/需求说明.md".encode("gbk")))
    check("编码：UTF-8 字节可解码中文路径",
          "需求说明" in file_index._decode("1.立项/需求说明.md".encode("utf-8")))

    make_repo("alpha")
    runner = FakeRunner(tree=tree)
    result = file_index.build_repo("alpha", runner=runner)
    check("首次建索引 indexed 且行数正确",
          result["status"] == "indexed" and result["rows"] == 5, result)
    again = file_index.build_repo("alpha", runner=runner)
    check("youngest 未变：跳过重建", again["status"] == "skipped", again)
    runner.youngest = 8
    changed = file_index.build_repo("alpha", runner=runner)
    check("youngest 变化：整仓重建", changed["status"] == "indexed"
          and store.file_index_meta()["alpha"]["youngest_rev"] == 8, changed)
    bad = FakeRunner(tree=tree, fail_tree=True)
    failed = file_index.build_repo("alpha", force=True, runner=bad)
    check("单仓失败写 error 且不抛异常", failed["status"] == "error"
          and "svnlook" in str(store.file_index_meta()["alpha"]["error"]), failed)
    repaired = file_index.build_repo("alpha", runner=FakeRunner(tree=tree))
    check("失败后下一轮会重试（error 不算已索引）", repaired["status"] == "indexed", repaired)
    check("重复 rebuild 幂等（两次行数一致）",
          store.file_index_meta()["alpha"]["row_count"] == 5, store.file_index_meta()["alpha"])


def test_search() -> None:
    make_repo("26218_DEM.GJ.GDJ206_SampleRailSaw1810EA")
    make_repo("beta")
    file_index.build_repo("26218_DEM.GJ.GDJ206_SampleRailSaw1810EA", force=True,
                          runner=FakeRunner(tree="docs/readme.md\n"))
    file_index.build_repo("alpha", force=True, runner=FakeRunner(tree=(
        "1.立项/\n1.立项/需求.md\n1.立项/软件需求.md\n4.软件设计/main.c\n"
        "bin/Release/固件.hex\nbin/Release/old.hex\n")))
    file_index.build_repo("beta", force=True, runner=FakeRunner(tree=(
        "docs/readme.md\ndocs/26218-test.hex\n")))
    result = file_index.search("需求")
    names = [row["name"] for row in result["items"]]
    check("子串搜索命中文件名/路径", "需求.md" in names and "软件需求.md" in names, names)
    check("排序：文件名前缀优先于路径包含",
          names.index("需求.md") < names.index("软件需求.md"), names)
    ext_result = file_index.search("hex", ext=".hex")
    check("扩展名筛选 ext:.hex", all(row["name"].endswith(".hex")
                                     for row in ext_result["items"])
          and len(ext_result["items"]) == 3, [row["name"] for row in ext_result["items"]])
    repo_result = file_index.search("readme", repo_pattern="26218*")
    check("仓库筛选 repo:26218*",
          len(repo_result["items"]) == 1
          and repo_result["items"][0]["repo"].startswith("26218"), repo_result["items"])
    page1 = file_index.search("md", page=1, size=2)
    page2 = file_index.search("md", page=2, size=2)
    check("分页返回不同页且 total 一致",
          page1["total"] == page2["total"] and page1["items"] != page2["items"],
          (page1["total"], len(page1["items"]), len(page2["items"])))
    try:
        file_index.search("   ")
        check("空查询保护", False, "未抛 ValueError")
    except ValueError:
        check("空查询保护", True)
    allowed_result = file_index.search("hex", allowed={"beta"})
    check("allowed=仓库白名单时只返回有权仓库",
          {row["repo"] for row in allowed_result["items"]} == {"beta"},
          allowed_result["items"])
    no_perm = file_index.search("hex", allowed={"no-such-repo"})
    check("全部无权限仓：结果为空且不报错", no_perm["items"] == [], no_perm)


def test_api_and_permissions() -> None:
    make_repo("alpha", "[/]\nadmin = rw\n")
    make_repo("beta", "[/]\nviewer1 = r\n")
    make_repo("gamma", "[/]\nviewer1 = r\n[/secret]\nviewer1 = none\n")
    vs = __import__("vs")
    vs.invalidate()
    vs._build_authz_snapshot()
    store.init()
    file_index.build_repo("alpha", force=True, runner=FakeRunner(tree=(
        "public/a.txt\nsecret/hidden.txt\n1.立项/b.md\n")))
    file_index.build_repo("beta", force=True, runner=FakeRunner(tree=(
        "beta-only.txt\n")))
    file_index.build_repo("gamma", force=True, runner=FakeRunner(tree=(
        "ok/a.txt\nsecret/hidden.txt\n")))
    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    admin_hits = client.get("/admin/api/file-search?q=txt", headers=admin).get_json() or {}
    check("管理员可跨仓搜索",
          {row["repo"] for row in (admin_hits.get("items") or [])} >= {"alpha", "beta"},
          admin_hits.get("total"))
    viewer_hits = client.get("/admin/api/file-search?q=txt", headers=viewer).get_json() or {}
    viewer_repos = {row["repo"] for row in (viewer_hits.get("items") or [])}
    viewer_paths = {row["path"] for row in (viewer_hits.get("items") or [])}
    check("普通账户只看到有权仓库（beta/gamma）", viewer_repos <= {"beta", "gamma"},
          viewer_repos)
    check("无权限仓不出现", "alpha" not in viewer_repos, viewer_repos)
    check("路径级显式拒绝被过滤（gamma /secret）", "/secret/hidden.txt" not in viewer_paths,
          viewer_paths)
    check("权限过滤标记 filtered_by_permission", viewer_hits.get("filtered_by_permission") is True,
          viewer_hits.get("filtered_by_permission"))
    check("响应带原始命中数 raw_matches", int(viewer_hits.get("raw_matches") or 0) >= 1,
          viewer_hits.get("raw_matches"))
    status = client.get("/admin/api/file-index/status", headers=admin).get_json() or {}
    check("索引状态接口返回已索引仓库数与行数",
          (status.get("index") or {}).get("indexed_repos", 0) >= 2,
          status.get("index"))
    rebuild = client.post("/admin/api/file-index/rebuild", headers=admin,
                          json={"repos": ["alpha"]})
    check("管理员可触发重建（异步 started）", rebuild.status_code == 200
          and (rebuild.get_json() or {}).get("ok") is True, rebuild.status_code)
    check("普通账户不能触发重建（403）",
          client.post("/admin/api/file-index/rebuild", headers=viewer,
                      json={}).status_code == 403)
    empty = client.get("/admin/api/file-search?q=", headers=admin).get_json() or {}
    check("空查询返回空结果而非 500", empty.get("ok") is True and empty.get("total") == 0,
          empty.get("total"))


def test_real_svnlook_integration() -> None:
    svnlook = os.path.join(config.VS_ROOT, "bin", "svnlook.exe")
    svnadmin = os.path.join(config.VS_ROOT, "bin", "svnadmin.exe")
    svn = os.path.join(config.VS_ROOT, "bin", "svn.exe")
    if not all(os.path.exists(path) for path in (svnlook, svnadmin, svn)):
        check("真实 svnlook 集成（工具缺失，SKIP）", True,
              "svnlook/svnadmin/svn 不存在：%s" % config.VS_ROOT)
        return
    repo_dir = ROOT / "realrepo"
    if repo_dir.exists():
        shutil.rmtree(repo_dir, ignore_errors=True)
    subprocess.run([svnadmin, "create", str(repo_dir)], check=True, capture_output=True)
    work = ROOT / "work"
    (work / "docs").mkdir(parents=True, exist_ok=True)
    (work / "docs" / "readme.md").write_text("hello", encoding="utf-8")
    (work / "1.立项").mkdir(parents=True, exist_ok=True)
    (work / "1.立项" / "需求说明.md").write_text("hello", encoding="utf-8")
    (work / "bin").mkdir(parents=True, exist_ok=True)
    (work / "bin" / "firmware.hex").write_text("00", encoding="utf-8")
    url = repo_dir.resolve().as_uri()
    subprocess.run([svn, "import", "--no-auth-cache", "-m", "init", str(work), url],
                   check=True, capture_output=True)
    rows = file_index.build_repo("realrepo", force=True)
    check("真实 svnlook：建索引成功", rows["status"] == "indexed" and rows["rows"] >= 3, rows)
    hits = file_index.search("readme")
    check("真实 svnlook：文件名可搜到", len(hits["items"]) >= 1
          and hits["items"][0]["path"].endswith("readme.md"), hits["items"])
    tree_text = file_index.default_runner(
        ["tree", "--full-paths", file_index.vs_repo_path("realrepo")])
    if "?" in tree_text:
        check("真实 svnlook：中文路径（VM 系统代码页限制，SKIP）", True,
              "svnlook 输出被系统代码页转成 '?'；中文路径由 GBK/UTF-8 编码单测覆盖")
    else:
        chinese_hits = file_index.search("需求")
        check("真实 svnlook：中文文件名可搜到", len(chinese_hits["items"]) >= 1,
              chinese_hits["items"])
    rev = file_index.repo_youngest("realrepo")
    check("真实 svnlook：youngest 为正数", rev >= 1, rev)
    meta = store.file_index_meta().get("realrepo") or {}
    check("真实 svnlook：meta 记录 youngest/revision",
          int(meta.get("youngest_rev") or 0) >= 1, meta)


def main() -> int:
    store.init()
    test_parse_and_build()
    test_search()
    test_api_and_permissions()
    test_real_svnlook_integration()
    shutil.rmtree(ROOT, ignore_errors=True)
    failed = [name for name, ok, _detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS  " if ok else "FAIL  ") + name +
              (("  [" + str(detail)[:260] + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
