"""回归：深层路径搜索的墙钟预算（生产 P1：deep=1 曾耗时 11.8 s）。

背景：`GET /admin/api/search?deep=1` 最多串行遍历 `SEARCH_PATH_LIMIT=40` 个仓，
每仓一次 HTTP `svn ls -R`。1047 仓/85 GB 的生产实测 11.8 s 才返回 46 字节，
并占用 waitress 一个线程。修复：deep 循环每仓开始前检查
`config.SEARCH_PATH_BUDGET_MS`（默认 6000 ms），超预算立即停止，并在响应
deep 分支返回 `partial/scanned/total`（前端据此提示“部分结果”）。

本测试用注入的慢速 `vs.repo_tree` 复现预算场景，不依赖真实 SVN/网络：
* 超预算：请求在“预算 + 一个仓”内返回，`partial=True`、`scanned < total`；
* 不超预算：`partial=False`、`scanned == total`；
* `repo` 单仓 scope 与 `deep=0` 的旧行为/字段不变（非 deep 分支不新增字段）；
* 命中 >400 提前结束、`allowed` 权限池过滤保持原样；
* `VSVSN_SEARCH_PATH_BUDGET_MS` 环境变量可改预算，默认 6000。

Run:  python tests\\test_search_deep_budget.py
Exit: 0 = 全过；1 = 有失败。
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-search-budget-"))
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT / "repos")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
os.environ["VSVSN_DISABLE_FILE_INDEX_THREAD"] = "1"
for folder in ("_data", "_backup_db", "repos", "_templates"):
    (ROOT / folder).mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    '{"superadmins": ["admin"], "admins": [], "viewers": []}', encoding="utf-8")
BACKEND = Path(__file__).resolve().parent.parent / "backend"
# run.py normally puts the vendored dependencies on sys.path; tests import app
# directly, so do the same here (host dev interpreter has no Flask installed).
sys.path.insert(0, str(BACKEND / "vendor"))
sys.path.insert(0, str(BACKEND))

import app as app_module  # noqa: E402
import config  # noqa: E402
import store  # noqa: E402
import vs  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []
HEADERS = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
DEEP_KEYS = {"ok", "items", "deep", "scope", "partial", "scanned", "total"}

_ORIGINAL = {
    "repo_tree": vs.repo_tree,
    "repo_exists": vs.repo_exists,
    "_visible_names": app_module._visible_names,
    "maybe_refresh": app_module.indexer.maybe_refresh,
    "budget": config.SEARCH_PATH_BUDGET_MS,
}


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


def restore() -> None:
    vs.repo_tree = _ORIGINAL["repo_tree"]
    vs.repo_exists = _ORIGINAL["repo_exists"]
    app_module._visible_names = _ORIGINAL["_visible_names"]
    app_module.indexer.maybe_refresh = _ORIGINAL["maybe_refresh"]
    config.SEARCH_PATH_BUDGET_MS = _ORIGINAL["budget"]


def seed_repos(count: int, prefix: str = "repo") -> list[str]:
    names = ["%s%02d" % (prefix, index) for index in range(1, count + 1)]
    for name in names:
        store.upsert_repo_stat({"name": name, "revision": 1, "last_changed": "",
                                "last_author": "", "size_bytes": 0, "uuid": "",
                                "last_message": "", "error": ""})
    return names


def install_fake_tree(sleep: float, lines_for=None) -> list[str]:
    """Replace vs.repo_tree with a slow stub; returns the call log."""
    calls: list[str] = []

    def fake(name: str) -> list[str]:
        calls.append(name)
        if sleep:
            time.sleep(sleep)
        if lines_for is not None:
            return lines_for(name)
        return ["docs/needle-%s.txt" % name, "trunk/readme.md", "1.立项/需求.md"]

    vs.repo_tree = fake
    return calls


def get_search(query: str, **params):
    from urllib.parse import urlencode

    query_string = urlencode({"q": query, **params})
    started = time.monotonic()
    response = app_module.app.test_client().get(
        "/admin/api/search?" + query_string, headers=HEADERS)
    elapsed = time.monotonic() - started
    return response.get_json() or {}, elapsed, response.status_code


def reset_store() -> None:
    with store.connect() as conn:
        conn.execute("DELETE FROM repo_stats")


# ---------------------------------------------------------------- cases --
def test_budget_stops_deep() -> None:
    restore()
    reset_store()
    names = seed_repos(12)
    calls = install_fake_tree(sleep=0.060)
    config.SEARCH_PATH_BUDGET_MS = 20
    app_module.indexer.maybe_refresh = lambda: None
    app_module._visible_names = lambda user, role: None
    try:
        payload, elapsed, status = get_search("needle", deep="1")
        check("超预算：HTTP 200 且响应结构含约定字段",
              status == 200 and set(payload) == DEEP_KEYS, payload)
        check("超预算：deep/scope 字段保持旧语义",
              payload.get("deep") is True and payload.get("scope") == "", payload)
        check("超预算：partial=True、scanned<total、scanned 为实际遍历完的仓数",
              payload.get("partial") is True and payload.get("total") == len(names)
              and isinstance(payload.get("scanned"), int)
              and 0 < payload["scanned"] < payload["total"], payload)
        check("超预算：类型正确（partial bool、scanned/total int）",
              isinstance(payload.get("partial"), bool)
              and isinstance(payload.get("scanned"), int)
              and isinstance(payload.get("total"), int), payload)
        check("超预算：只启动到截止前的那一个仓（不继续遍历）",
              calls == names[:1], calls)
        check("超预算：请求在“预算 + 一个仓”内返回（12 仓*60ms 的旧行为会 >0.6s）",
              elapsed < 0.09 + 0.06 + 0.40, "elapsed=%.3fs calls=%r" % (elapsed, calls))
        check("超预算：items 仍是命中列表（含部分结果）",
              isinstance(payload.get("items"), list) and len(payload["items"]) >= 1,
              payload.get("items"))
    finally:
        restore()


def test_under_budget_is_complete() -> None:
    restore()
    reset_store()
    names = seed_repos(5)
    install_fake_tree(sleep=0.001)
    config.SEARCH_PATH_BUDGET_MS = 60000
    app_module.indexer.maybe_refresh = lambda: None
    app_module._visible_names = lambda user, role: None
    try:
        payload, elapsed, status = get_search("needle", deep="1")
        check("不超预算：partial=False 且 scanned==total",
              status == 200 and payload.get("partial") is False
              and payload.get("scanned") == payload.get("total") == len(names), payload)
        check("不超预算：每个仓都有路径命中",
              {item["repo"] for item in payload.get("items") or []} == set(names),
              payload.get("items"))
        check("不超预算：请求快速返回", elapsed < 2.0, "elapsed=%.3fs" % elapsed)
    finally:
        restore()


def test_scope_and_deep0_unchanged() -> None:
    restore()
    reset_store()
    seed_repos(4)
    calls = install_fake_tree(sleep=0)
    config.SEARCH_PATH_BUDGET_MS = 60000
    app_module.indexer.maybe_refresh = lambda: None
    app_module._visible_names = lambda user, role: None
    vs.repo_exists = lambda name: True
    try:
        scoped, _elapsed, status = get_search("needle", deep="1", repo="repo02")
        check("scope 单仓：只遍历指定仓，命中 kind=path",
              status == 200 and calls == ["repo02"]
              and scoped.get("scope") == "repo02" and scoped.get("deep") is True
              and {item["repo"] for item in scoped.get("items") or []} == {"repo02"}
              and all(item["kind"] == "path" for item in scoped.get("items") or []),
              {"calls": calls, "scope": scoped.get("scope")})
        check("scope 单仓：deep 分支同样给出完整计数（1/1、partial=False）",
              scoped.get("partial") is False and scoped.get("scanned") == 1
              and scoped.get("total") == 1, scoped)

        calls.clear()
        plain, _elapsed, status = get_search("needle", repo="repo02")
        check("scope 单仓 + deep=0：仍浏览该仓路径（旧行为不变）",
              status == 200 and calls == ["repo02"]
              and plain.get("deep") is False and plain.get("scope") == "repo02"
              and any(item["kind"] == "path" for item in plain.get("items") or []),
              {"calls": calls, "deep": plain.get("deep")})
        check("scope + deep=0：非 deep 分支不新增字段",
              set(plain) == {"ok", "items", "deep", "scope"}, list(plain))

        calls.clear()
        off, _elapsed, status = get_search("needle", deep="0")
        check("deep=0 无 repo：不遍历任何仓（保持旧行为）",
              status == 200 and calls == [] and off.get("deep") is False, calls)
        check("deep=0：响应字段与旧契约完全一致（无 partial/scanned/total）",
              set(off) == {"ok", "items", "deep", "scope"}, list(off))
        name_hit, _elapsed, _status = get_search("repo03", deep="0")
        check("deep=0：仓库名命中 kind=repo 仍可用",
              any(item["repo"] == "repo03" and item["kind"] == "repo"
                  for item in name_hit.get("items") or []), name_hit.get("items"))
    finally:
        restore()


def test_hit_cap_preserved() -> None:
    restore()
    reset_store()
    seed_repos(3)

    def lines_for(name: str) -> list[str]:
        if name != "repo01":
            return ["docs/needle-%s.txt" % name]
        return ["big/needle-%03d.txt" % index for index in range(500)]

    install_fake_tree(sleep=0, lines_for=lines_for)
    config.SEARCH_PATH_BUDGET_MS = 60000
    app_module.indexer.maybe_refresh = lambda: None
    app_module._visible_names = lambda user, role: None
    try:
        payload, _elapsed, status = get_search("needle", deep="1")
        check("命中 >400：仍提前结束，响应最多 60 条",
              status == 200 and len(payload.get("items") or []) == 60, payload)
        check("命中 >400：未遍历完的仓不计入 scanned，partial=True",
              payload.get("scanned") == 0 and payload.get("total") == 3
              and payload.get("partial") is True, payload)
    finally:
        restore()


def test_allowed_pool_respected() -> None:
    restore()
    reset_store()
    seed_repos(6)
    calls = install_fake_tree(sleep=0)
    config.SEARCH_PATH_BUDGET_MS = 60000
    app_module.indexer.maybe_refresh = lambda: None
    app_module._visible_names = lambda user, role: {"repo02", "repo03"}
    try:
        payload, _elapsed, status = get_search("needle", deep="1")
        check("权限过滤：候选池只含 allowed 仓库（total=2）",
              status == 200 and payload.get("total") == 2
              and payload.get("scanned") == 2 and payload.get("partial") is False
              and set(calls) == {"repo02", "repo03"}, {"payload": payload, "calls": calls})
    finally:
        restore()


def test_budget_env_and_default() -> None:
    restore()
    env = dict(os.environ, PYTHONPATH=str(BACKEND))
    default = subprocess.run([sys.executable, "-c",
                              "import config; print(config.SEARCH_PATH_BUDGET_MS)"],
                             cwd=str(BACKEND), env=env, capture_output=True)
    check("config 默认预算 6000 ms",
          default.returncode == 0 and default.stdout.strip() == b"6000",
          default.stdout + default.stderr)
    env["VSVSN_SEARCH_PATH_BUDGET_MS"] = "1234"
    custom = subprocess.run([sys.executable, "-c",
                             "import config; print(config.SEARCH_PATH_BUDGET_MS)"],
                            cwd=str(BACKEND), env=env, capture_output=True)
    check("VSVSN_SEARCH_PATH_BUDGET_MS 可配置预算",
          custom.returncode == 0 and custom.stdout.strip() == b"1234",
          custom.stdout + custom.stderr)


def main() -> int:
    store.init()
    test_budget_stops_deep()
    test_under_budget_is_complete()
    test_scope_and_deep0_unchanged()
    test_hit_cap_preserved()
    test_allowed_pool_respected()
    test_budget_env_and_default()
    import shutil

    shutil.rmtree(ROOT, ignore_errors=True)
    failed = [name for name, ok, _detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS  " if ok else "FAIL  ") + name
              + (("  [" + str(detail)[:260] + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
