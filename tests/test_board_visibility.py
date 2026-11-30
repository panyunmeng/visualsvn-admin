"""看板类只读接口的仓库可见性回归（rc26/rc27 越权修复）。

缺陷：``/admin/api/doc-completeness``、``/admin/api/delivery-readiness``（含 CSV 导出）与
``/admin/api/repo-tags`` 原来只按角色放行，viewer 能看到**全部**产品仓的仓名、资料缺口、
就绪度与标签；而仓库列表/提交/活跃度等接口都按 ``_user_scope().readable`` 过滤。
本文件校验：viewer 只拿到可读仓；admin/superadmin 保持全量；看板汇总在过滤后的集合上
计算（首页卡与列表同口径）；无任何授权的 viewer 得到空列表/0 计数而不是报错。

为什么单独建文件而不扩 ``test_visibility_cache.py``：后者是不依赖 SQLite/Flask 的 authz
快照单元测试；本组要建临时仓库 + store + Flask test client，并交叉断言两个 viewer，
合并会把纯 scope 单测变成集成测试。

Run:  python tests\\test_board_visibility.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-board-vis-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
# 这些后台线程会自己重算看板/标签，和本测试的固定数据抢时序
os.environ["VSVSN_DISABLE_DOC_COMPLETENESS_THREAD"] = "1"
os.environ["VSVSN_DISABLE_QUALITY_REPORT_THREAD"] = "1"
os.environ["VSVSN_DISABLE_REPO_TAGS_THREAD"] = "1"
os.environ["VSVSN_DISABLE_FILE_INDEX_THREAD"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import delivery_readiness as delivery  # noqa: E402
import doc_completeness as docs  # noqa: E402
import file_index  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:500]))


REPO_A = "26218_DEM.GJ.GDJ206_示例客户"
REPO_B = "26220_DEM.GJ.LJ231_博潮"
REPO_C = "26223_DEM.GJ.PGJ209_浩克"

DELIVERY_ALL = [
    "/1.立项/1.2客户需求规格书.docx",
    "/1.立项/1.1客户资料/产品承认书.pdf",
    "/2.硬件设计/原理图.SchDoc",
    "/3.生产HEX/HW(V1.00)_SW(V1.00)_SUM(00129BC9)_20260909.hex",
    "/2.BOM单/主板BOM.xlsx",
    "/4.生产测试标准/测试标准.pdf",
    "/7.认证资料/CE证书.pdf",
    "/8.异常处理记录/异常记录.docx",
]

HEADERS = {
    "superadmin": {"X-Remote-User": "admin", "X-VSVN-Console": "1"},
    "admin": {"X-Remote-User": "manager", "X-VSVN-Console": "1"},
    "alice": {"X-Remote-User": "alice", "X-VSVN-Console": "1"},
    "bob": {"X-Remote-User": "bob", "X-VSVN-Console": "1"},
    "carol": {"X-Remote-User": "carol", "X-VSVN-Console": "1"},
}


def make_repo(name: str, authz: str, files: list[str]) -> None:
    folder = ROOT / name
    (folder / "conf").mkdir(parents=True, exist_ok=True)
    (folder / "format").write_text("5\n", encoding="ascii")
    (folder / "conf" / "VisualSVN-SvnAuthz.ini").write_text(authz, encoding="utf-8")
    store.replace_file_index(name, [
        {"repo": name, "path": path, "name": path.rsplit("/", 1)[-1],
         "kind": "file", "size": 1, "revision": 1} for path in files], 1)


def repo_names(payload: dict) -> list[str]:
    return sorted(str(item.get("repo") or "") for item in (payload.get("repos") or []))


def tag_repos(payload: dict) -> list[str]:
    grouped = payload.get("grouped") or {}
    return sorted({str(row.get("repo") or "")
                   for rows in grouped.values() for row in rows})


def get(client, path: str, who: str):
    return client.get(path, headers=HEADERS[who])


def main() -> int:
    try:
        # 两个 viewer 交叉授权：alice 只读 A，bob 只读 B，C 谁都不给；carol 完全无授权。
        store.init()
        make_repo(REPO_A, "[/]\nalice = r\nadmin = rw\n", DELIVERY_ALL)
        make_repo(REPO_B, "[/]\nbob = r\nadmin = rw\n", ["/1.立项/需求.docx"])
        make_repo(REPO_C, "[/]\nadmin = rw\n", [])
        # 纯 admin 角色（无管理组）用于验证「admin 保持全量」不是靠组范围碰巧成立
        store.set_admin("manager", "admin", groups=["ops"])
        import vs

        vs.invalidate()
        vs._build_authz_snapshot()
        docs.recalc()
        store.upsert_repo_tag(REPO_A, "26218", "project", source="auto",
                              status="confirmed", confidence=0.9)
        store.upsert_repo_tag(REPO_B, "26220", "project", source="auto",
                              status="confirmed", confidence=0.9)
        app_module._invalidate_visibility()

        client = app_module.app.test_client()

        # ---------------------------------------------------------- 范围基线 --
        alice_scope = app_module._user_scope("alice", "viewer").get("readable") or set()
        bob_scope = app_module._user_scope("bob", "viewer").get("readable") or set()
        carol_scope = app_module._user_scope("carol", "viewer").get("readable") or set()
        check("范围基线：alice 只可读 A", alice_scope == {REPO_A}, alice_scope)
        check("范围基线：bob 只可读 B", bob_scope == {REPO_B}, bob_scope)
        check("范围基线：carol 无可读仓", not carol_scope, carol_scope)

        # -------------------------------------------- 产品资料完整性看板 RC26 --
        admin_doc = get(client, "/admin/api/doc-completeness", "superadmin")
        admin_doc_json = admin_doc.get_json() or {}
        check("资料看板：superadmin 200 且看到全部 3 个产品仓",
              admin_doc.status_code == 200 and repo_names(admin_doc_json) ==
              sorted([REPO_A, REPO_B, REPO_C]),
              (admin_doc.status_code, repo_names(admin_doc_json)))

        alice_doc = get(client, "/admin/api/doc-completeness", "alice")
        alice_doc_json = alice_doc.get_json() or {}
        alice_doc_text = alice_doc.get_data(as_text=True)
        check("资料看板：viewer alice 只看到可读仓 A",
              alice_doc.status_code == 200 and repo_names(alice_doc_json) == [REPO_A],
              (alice_doc.status_code, repo_names(alice_doc_json)))
        check("资料看板：alice 响应体不含不可读仓名 B/C",
              REPO_B not in alice_doc_text and REPO_C not in alice_doc_text)
        check("资料看板：alice 汇总只统计可读仓（product_repos=1，top_gaps 只来自 A）",
              (alice_doc_json.get("summary") or {}).get("product_repos") == 1,
              alice_doc_json.get("summary"))
        bob_doc_json = (get(client, "/admin/api/doc-completeness", "bob").get_json() or {})
        check("资料看板：viewer bob 只看到可读仓 B（交叉不可见 A）",
              repo_names(bob_doc_json) == [REPO_B] and REPO_A not in json.dumps(
                  bob_doc_json, ensure_ascii=False), repo_names(bob_doc_json))
        carol_doc = get(client, "/admin/api/doc-completeness", "carol")
        carol_doc_json = carol_doc.get_json() or {}
        carol_summary = carol_doc_json.get("summary") or {}
        check("资料看板：无授权 viewer 返回空列表/0 计数且不报错",
              carol_doc.status_code == 200 and repo_names(carol_doc_json) == []
              and carol_summary.get("product_repos") == 0
              and carol_summary.get("average_completeness") is None
              and carol_summary.get("top_gaps") == [],
              (carol_doc.status_code, carol_summary))

        alice_doc_csv = get(client, "/admin/api/doc-completeness/export", "alice").get_data(as_text=True)
        check("资料看板 CSV：alice 只导出可读仓 A",
              REPO_A in alice_doc_csv and REPO_B not in alice_doc_csv
              and REPO_C not in alice_doc_csv, alice_doc_csv[:200])
        carol_doc_csv = get(client, "/admin/api/doc-completeness/export", "carol").get_data(as_text=True)
        check("资料看板 CSV：无授权 viewer 只有表头、无仓名",
              REPO_A not in carol_doc_csv and REPO_B not in carol_doc_csv
              and REPO_C not in carol_doc_csv, carol_doc_csv[:200])
        admin_doc_csv = get(client, "/admin/api/doc-completeness/export", "superadmin").get_data(as_text=True)
        check("资料看板 CSV：admin 仍导出全量 3 仓",
              all(name in admin_doc_csv for name in (REPO_A, REPO_B, REPO_C)))

        # ------------------------------------------------- 交付就绪度 RC27 --
        admin_delivery_json = (get(client, "/admin/api/delivery-readiness",
                                  "superadmin").get_json() or {})
        admin_summary = admin_delivery_json.get("summary") or {}
        check("交付就绪：superadmin 看到全部 3 仓共 3 条状态",
              repo_names(admin_delivery_json) == sorted([REPO_A, REPO_B, REPO_C])
              and admin_summary.get("total") == 3
              and (admin_summary.get("ready", 0) + admin_summary.get("gap", 0)
                   + admin_summary.get("not_started", 0)) == 3, admin_summary)

        alice_delivery = get(client, "/admin/api/delivery-readiness", "alice")
        alice_delivery_json = alice_delivery.get_json() or {}
        alice_delivery_summary = alice_delivery_json.get("summary") or {}
        alice_delivery_text = alice_delivery.get_data(as_text=True)
        check("交付就绪：viewer alice 只看到可读仓 A 且判就绪",
              alice_delivery.status_code == 200
              and repo_names(alice_delivery_json) == [REPO_A]
              and alice_delivery_summary.get("total") == 1
              and alice_delivery_summary.get("ready") == 1,
              (repo_names(alice_delivery_json), alice_delivery_summary))
        check("交付就绪：alice 响应体不含不可读仓名 B/C",
              REPO_B not in alice_delivery_text and REPO_C not in alice_delivery_text)
        check("交付就绪：首页卡口径与列表一致（同一接口 summary.total=len(repos)=1，"
              "三态和=1）",
              alice_delivery_summary.get("total") == len(alice_delivery_json.get("repos") or [])
              and (alice_delivery_summary.get("ready", 0)
                   + alice_delivery_summary.get("gap", 0)
                   + alice_delivery_summary.get("not_started", 0)) == 1,
              alice_delivery_summary)
        bob_delivery_json = (get(client, "/admin/api/delivery-readiness", "bob").get_json() or {})
        bob_delivery_summary = bob_delivery_json.get("summary") or {}
        check("交付就绪：viewer bob 只看到可读仓 B（交叉不可见 A）且有缺口",
              repo_names(bob_delivery_json) == [REPO_B]
              and bob_delivery_summary.get("total") == 1
              and bob_delivery_summary.get("gap") == 1, bob_delivery_summary)
        carol_delivery = get(client, "/admin/api/delivery-readiness", "carol")
        carol_delivery_json = carol_delivery.get_json() or {}
        carol_delivery_summary = carol_delivery_json.get("summary") or {}
        check("交付就绪：无授权 viewer 返回空列表/0 计数且不报错",
              carol_delivery.status_code == 200
              and repo_names(carol_delivery_json) == []
              and carol_delivery_summary.get("total") == 0
              and carol_delivery_summary.get("ready") == 0
              and carol_delivery_summary.get("gap") == 0
              and carol_delivery_summary.get("not_started") == 0,
              (carol_delivery.status_code, carol_delivery_summary))
        check("交付就绪：过滤发生在聚合层（viewer 汇总 1 ≠ admin 全量 3）",
              alice_delivery_summary.get("total") != admin_summary.get("total"),
              (alice_delivery_summary.get("total"), admin_summary.get("total")))

        alice_delivery_csv = get(client, "/admin/api/delivery-readiness/export",
                                "alice").get_data(as_text=True)
        check("交付就绪 CSV：alice 只导出可读仓 A",
              REPO_A in alice_delivery_csv and REPO_B not in alice_delivery_csv
              and REPO_C not in alice_delivery_csv, alice_delivery_csv[:200])
        admin_delivery_csv = get(client, "/admin/api/delivery-readiness/export",
                                 "superadmin").get_data(as_text=True)
        check("交付就绪 CSV：admin 仍导出全量 3 仓",
              all(name in admin_delivery_csv for name in (REPO_A, REPO_B, REPO_C)))

        # ---------------------------------------------------- 仓库标签 RC24 --
        alice_tags = get(client, "/admin/api/repo-tags", "alice")
        alice_tags_json = alice_tags.get_json() or {}
        check("仓库标签：viewer alice 只看到可读仓 A 的标签",
              alice_tags.status_code == 200 and alice_tags_json.get("rows") == 1
              and tag_repos(alice_tags_json) == [REPO_A],
              (alice_tags_json.get("rows"), tag_repos(alice_tags_json)))
        check("仓库标签：alice 响应体不含不可读仓名 B/C",
              REPO_B not in alice_tags.get_data(as_text=True)
              and REPO_C not in alice_tags.get_data(as_text=True))
        probe = get(client, "/admin/api/repo-tags?repo=" + REPO_B, "alice").get_json() or {}
        # 请求参数本身包含仓名，回显 repo 不算泄露；关键是分组与标签为空。
        check("仓库标签：viewer 指定不可读仓返回空标签（不泄露是否存在）",
              probe.get("rows") == 0 and (probe.get("tags") or []) == []
              and (probe.get("grouped") or {}) == {}, probe)
        admin_tags_json = (get(client, "/admin/api/repo-tags", "superadmin").get_json() or {})
        check("仓库标签：admin 仍看到 A+B 的标签",
              admin_tags_json.get("rows") == 2
              and tag_repos(admin_tags_json) == sorted([REPO_A, REPO_B]),
              (admin_tags_json.get("rows"), tag_repos(admin_tags_json)))
        carol_tags_json = (get(client, "/admin/api/repo-tags", "carol").get_json() or {})
        check("仓库标签：无授权 viewer 0 行",
              carol_tags_json.get("rows") == 0 and tag_repos(carol_tags_json) == [],
              carol_tags_json.get("rows"))

        # 已有的仓库搜索本来就过滤，这里确认同一 allowed 口径仍然成立
        alice_search_json = (get(client, "/admin/api/repo-search?q=262&size=50",
                                 "alice").get_json() or {})
        alice_search_names = sorted(str(item.get("name") or "")
                                    for item in (alice_search_json.get("items") or []))
        check("仓库搜索：viewer 结果仍只含可读仓（同 allowed 口径）",
              alice_search_names == [REPO_A], alice_search_names)

        # ------------------------------------------ 文件索引状态（瞬时仓名） --
        file_index._write_progress({"running": True, "total": 3, "done": 1, "rows": 5,
                                    "current": REPO_B})
        viewer_status = (get(client, "/admin/api/file-index/status", "alice").get_json() or {})
        admin_status = (get(client, "/admin/api/file-index/status", "superadmin").get_json() or {})
        check("索引状态：viewer 看不到正在索引的仓名 progress.current",
              "current" not in ((viewer_status.get("index") or {}).get("progress") or {})
              and ((viewer_status.get("index") or {}).get("progress") or {}).get("running") is True,
              (viewer_status.get("index") or {}).get("progress"))
        check("索引状态：admin 保持原样（含 progress.current）",
              ((admin_status.get("index") or {}).get("progress") or {}).get("current") == REPO_B,
              (admin_status.get("index") or {}).get("progress"))
        file_index._write_progress({"running": False})

        # ------------------------------------------- admin/superadmin 全量 --
        admin_doc_json2 = (get(client, "/admin/api/doc-completeness", "admin").get_json() or {})
        admin_delivery2 = (get(client, "/admin/api/delivery-readiness", "admin").get_json() or {})
        check("角色口径：纯 admin（无管理组）资料看板仍全量",
              repo_names(admin_doc_json2) == sorted([REPO_A, REPO_B, REPO_C]),
              repo_names(admin_doc_json2))
        check("角色口径：纯 admin（无管理组）交付就绪仍全量",
              (admin_delivery2.get("summary") or {}).get("total") == 3,
              (admin_delivery2.get("summary") or {}).get("total"))
        admin_tags2 = (get(client, "/admin/api/repo-tags", "admin").get_json() or {})
        check("角色口径：纯 admin（无管理组）标签仍全量",
              admin_tags2.get("rows") == 2, admin_tags2.get("rows"))
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)

    failed = [name for name, ok, _detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS  " if ok else "FAIL  ") + name +
              (("  [" + detail + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
