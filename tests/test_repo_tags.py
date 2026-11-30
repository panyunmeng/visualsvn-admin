"""rc24 仓库搜索与自动标签回归：确定性推断、锁定/人工优先、搜索分面、API 权限。

Run:  python tests\\test_repo_tags.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-repotags-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
os.environ["VSVSN_DISABLE_REPO_TAGS_THREAD"] = "1"
os.environ["VSVSN_DISABLE_FILE_INDEX_THREAD"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import repo_tags  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


def test_inference() -> None:
    parsed = repo_tags.parse_repo_name("26218_DEM.GJ.GDJ206_示例客户40V轨道锯1810EA")
    check("仓名解析：项目编号", parsed["project"] == "26218", parsed)
    check("仓名解析：系列段 ACME.GJ.GDJ206",
          parsed["series"] == "ACME.GJ.GDJ206" and not parsed["series_pending"], parsed)
    check("仓名解析：描述为最后一个下划线段",
          parsed["description"] == "SampleRailSaw1810EA", parsed["description"])
    abnormal = repo_tags.parse_repo_name("audit-lab")
    check("非产品仓：项目编号=非产品仓、系列待确认",
          abnormal["project"] == "非产品仓" and abnormal["series"] == "待确认"
          and abnormal["series_pending"], abnormal)
    pending = repo_tags.parse_repo_name("26230_not-a-series_exp")
    check("异常仓名：系列待确认（不瞎猜）",
          pending["series"] == "待确认" and pending["series_pending"], pending)
    chinese = repo_tags.parse_repo_name("26234_DEM.KGJ.JSJ201_开创24V金属锯97684")
    check("中文描述仓名可解析", chinese["project"] == "26234"
          and chinese["series"] == "ACME.KGJ.JSJ201", chinese)

    stage_cases = [
        ("量产", ["/3.生产HEX/固件.hex", "/1.立项/需求.docx"]),
        ("量产", ["/2.BOM单/BOM.xlsx", "/0.产品承认书/承认书.pdf"]),
        ("开发中", ["/2.硬件设计/原理图.pdf"]),
        ("开发中", ["/4.软件设计/main.c"]),
        ("空壳", ["/3.生产HEX/HEX模板.hex", "/2.BOM单/BOM模板.xlsx"]),
        ("空壳", []),
    ]
    for expected, files in stage_cases:
        tag, _confidence, why = repo_tags.infer_stage(files)
        check("阶段推断：%s（%s）" % (expected, why), tag == expected, (tag, files))
    check("阶段：模板占位不算真实文件",
          repo_tags.is_real_file("/3.生产HEX/HEX模板.hex") is False
          and repo_tags.is_real_file("/3.生产HEX/固件.hex") is True)

    now = time.time()
    check("活跃度：≤90 天 = 活跃",
          repo_tags.infer_activity(time.strftime("%Y-%m-%dT%H:%M:%S",
                                                 time.localtime(now - 10 * 86400)), now)[0] == "活跃")
    check("活跃度：91～365 天 = 低频",
          repo_tags.infer_activity(time.strftime("%Y-%m-%dT%H:%M:%S",
                                                 time.localtime(now - 120 * 86400)), now)[0] == "低频")
    check("活跃度：>365 天 = 沉寂",
          repo_tags.infer_activity(time.strftime("%Y-%m-%dT%H:%M:%S",
                                                 time.localtime(now - 400 * 86400)), now)[0] == "沉寂")
    check("活跃度：无时间记录 = 沉寂", repo_tags.infer_activity("", now)[0] == "沉寂")
    check("质量档：样本 <10 = 样本不足", repo_tags.infer_quality(5, 4)[0] == "样本不足")
    check("质量档：低占比 <10% = 良好", repo_tags.infer_quality(20, 1)[0] == "良好")
    check("质量档：10%～30% = 一般", repo_tags.infer_quality(20, 4)[0] == "一般")
    check("质量档：>30% = 偏低", repo_tags.infer_quality(20, 9)[0] == "偏低")
    check("拼音首字母：示例客户 -> ls",
          repo_tags.pinyin_initials("示例客户") == "ls", repo_tags.pinyin_initials("示例客户"))
    tags = repo_tags.infer_tags("26218_DEM.GJ.GDJ206_示例客户40V轨道锯1810EA", [], "", 0, 0, now)
    categories = {item["category"] for item in tags}
    check("自动标签覆盖 5 类且不含客户",
          categories == {"project", "series", "stage", "activity", "quality"}
          and "customer" not in categories, categories)


def test_store_lock_semantics() -> None:
    store.init()
    entries = [
        {"name": "26218_DEM.GJ.GDJ206_示例客户", "files": ["/3.生产HEX/a.hex"],
         "last_changed": "", "quality_sample": 0, "quality_low": 0},
        {"name": "audit-lab", "files": [], "last_changed": "", "quality_sample": 0,
         "quality_low": 0},
    ]
    first = repo_tags.rebuild(entries)
    check("首次重算写入自动标签", first["written"] >= 6, first)
    rows = store.repo_tags_rows()
    check("自动标签默认 pending",
          all(row["status"] == "pending" and row["source"] == "auto" for row in rows),
          rows[:2])
    store.upsert_repo_tag("26218_DEM.GJ.GDJ206_示例客户", "量产", "stage", source="manual",
                          status="confirmed", locked=1, confidence=1.0, explain="人工锁定")
    store.upsert_repo_tag("26218_DEM.GJ.GDJ206_示例客户", "ACME.GJ.GDJ206", "series",
                          source="manual", status="confirmed", locked=0, confidence=1.0,
                          explain="人工纠正")
    second = repo_tags.rebuild(entries)
    tag_map = {(row["repo"], row["category"]): row for row in store.repo_tags_rows()}
    locked_row = tag_map[("26218_DEM.GJ.GDJ206_示例客户", "stage")]
    check("锁定后重算不覆盖（仍为人工锁定的量产）",
          locked_row["tag"] == "量产" and locked_row["locked"] == 1
          and locked_row["source"] == "manual", locked_row)
    check("重算跳过锁定/人工类别", second["skipped_locked"] >= 1, second)
    check("未锁定类别仍更新为 pending",
          tag_map[("26218_DEM.GJ.GDJ206_示例客户", "activity")]["status"] == "pending")
    store.upsert_repo_tag("audit-lab", "项目编号", "project", source="manual",
                          status="deleted", locked=0, confidence=0, explain="人工删除")
    repo_tags.rebuild(entries)
    tomb = [row for row in store.repo_tags_rows()
            if row["repo"] == "audit-lab" and row["category"] == "project"
            and row["tag"] == "项目编号"]
    check("删除墓碑在重算后仍存在且不复活", len(tomb) == 1 and tomb[0]["status"] == "deleted",
          tomb)
    check("重算幂等：重复重算不产生重复主键",
          len({(row["repo"], row["tag"], row["category"])
               for row in store.repo_tags_rows()}) == len(store.repo_tags_rows()))


def test_search() -> None:
    entries = [
        {"name": "26218_DEM.GJ.GDJ206_示例客户40V轨道锯1810EA", "description": "SampleRailSaw1810EA",
         "tags": [{"category": "project", "tag": "26218", "status": "confirmed"},
                  {"category": "stage", "tag": "量产", "status": "confirmed"}]},
        {"name": "26219_DEM.GJ.YJ224_大吕20V无刷圆锯BS8670_AD", "description": "大吕20V无刷圆锯BS8670_AD",
         "tags": [{"category": "project", "tag": "26219", "status": "pending"},
                  {"category": "stage", "tag": "开发中", "status": "pending"}]},
        {"name": "26220_DEM.GJ.LJ231_博潮16V油锯启动器带反充", "description": "博潮16V油锯启动器带反充",
         "tags": [{"category": "stage", "tag": "空壳", "status": "pending"}]},
    ]
    result = repo_tags.search(entries, "26218")
    check("搜索：仓名前缀命中最前",
          result["items"][0]["name"].startswith("26218"), result["items"][:1])
    exact = repo_tags.search(entries, "26218_DEM.GJ.GDJ206_示例客户40V轨道锯1810EA")
    check("搜索：仓名完全匹配排第一", exact["items"][0]["name"].startswith("26218"))
    pinyin = repo_tags.search(entries, "ls")
    check("搜索：拼音首字母命中示例客户", any("示例客户" in item["name"] for item in pinyin["items"]),
          [item["name"] for item in pinyin["items"]])
    tags_only = repo_tags.search(entries, "量产")
    check("搜索：标签值命中", tags_only["total"] == 1
          and tags_only["items"][0]["name"].startswith("26218"),
          tags_only["total"])
    facets_all = repo_tags.search(entries, "")["facets"]
    check("分面：按类别统计标签数量（空查询=全量）",
          facets_all["stage"].get("量产") == 1 and facets_all["stage"].get("空壳") == 1,
          facets_all)
    filtered = repo_tags.search(entries, "", ["stage:空壳"])
    check("分面筛选 AND 语义（stage:空壳）",
          filtered["total"] == 1 and filtered["items"][0]["name"].startswith("26220"),
          filtered["total"])
    both = repo_tags.search(entries, "", ["project:26218", "stage:量产"])
    check("多标签筛选 AND（project+stage）", both["total"] == 1, both["total"])
    pending = repo_tags.search(entries, "")
    check("返回待确认标签数量", pending["pending_count"] >= 2, pending["pending_count"])
    check("空查询返回全部并按名称排序",
          pending["total"] == 3 and pending["items"][0]["name"].startswith("26218"),
          pending["total"])


def test_api() -> None:
    store.init()
    import vs

    def make_repo(name: str, files: list[str]) -> None:
        folder = ROOT / name
        (folder / "conf").mkdir(parents=True, exist_ok=True)
        (folder / "format").write_text("5\n", encoding="ascii")
        (folder / "conf" / "VisualSVN-SvnAuthz.ini").write_text(
            "[/]\nadmin = rw\nviewer1 = r\n", encoding="utf-8")
        store.replace_file_index(name, [
            {"repo": name, "path": path, "name": path.rsplit("/", 1)[-1],
             "kind": "file", "size": 1, "revision": 1} for path in files
        ], 1)

    make_repo("26218_DEM.GJ.GDJ206_示例客户40V轨道锯1810EA",
              ["/3.生产HEX/固件.hex", "/2.BOM单/BOM.xlsx"])
    make_repo("26299_audit-lab", [])
    vs.invalidate()
    vs._build_authz_snapshot()
    store.init()
    entries = app_module._repo_tag_entries()
    repo_tags.rebuild(entries)
    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    data = client.get("/admin/api/repo-tags?repo=26218_DEM.GJ.GDJ206_示例客户40V轨道锯1810EA",
                      headers=admin).get_json() or {}
    tags = data.get("tags") or []
    check("API：按仓返回标签与类别", len(tags) >= 5 and data.get("categories"),
          len(tags))
    check("API：自动标签状态为待确认",
          any(item["status"] == "pending" for item in tags), tags[:2])
    adjust = client.post("/admin/api/repo-tags", headers=admin,
                         json={"repo": "26218_DEM.GJ.GDJ206_示例客户40V轨道锯1810EA",
                               "action": "lock", "tag": "量产",
                               "category": "stage"}).get_json() or {}
    check("API：管理员可锁定标签", adjust.get("ok") is True, adjust)
    viewer_denied = client.post("/admin/api/repo-tags", headers=viewer,
                                json={"repo": "26218_DEM.GJ.GDJ206_示例客户40V轨道锯1810EA",
                                      "action": "lock", "tag": "量产",
                                      "category": "stage"})
    check("API：普通账户不能改标签（403）", viewer_denied.status_code == 403,
          viewer_denied.status_code)
    search = client.get("/admin/api/repo-search?q=26218&size=10", headers=admin).get_json() or {}
    check("API：仓库搜索命中并带分面/标签",
          search.get("total", 0) >= 1 and search.get("facets")
          and search["items"][0].get("tags"), search.get("total"))
    filtered = client.get("/admin/api/repo-search?tags=stage:量产", headers=admin).get_json() or {}
    check("API：标签筛选生效", filtered.get("total", 0) >= 1, filtered.get("total"))
    build = client.post("/admin/api/repo-tags/rebuild", headers=admin, json={}).get_json() or {}
    check("API：管理员可触发重算（异步或已在运行）",
          build.get("ok") is True and "started" in build, build)
    check("API：普通账户不能触发重算（403）",
          client.post("/admin/api/repo-tags/rebuild", headers=viewer,
                      json={}).status_code == 403)
    status = client.get("/admin/api/repo-tags/status", headers=admin).get_json() or {}
    check("API：状态含待确认/锁定计数",
          "pending" in (status.get("status") or {})
          and "locked" in (status.get("status") or {}), status)


def main() -> int:
    try:
        test_inference()
        test_store_lock_semantics()
        test_search()
        test_api()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    failed = [name for name, ok, _detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS  " if ok else "FAIL  ") + name +
              (("  [" + str(detail)[:260] + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
