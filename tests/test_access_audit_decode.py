"""访问审计 percent-encoding 解码与历史回填测试（纯临时目录）。

Run:  python tests\\test_access_audit_decode.py
Exit: 0 = all checks passed, 1 = at least one failure.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

DATA = tempfile.mkdtemp(prefix="vsadmin-audit-test-")
os.environ["VSVSN_ADMIN_DATA"] = DATA
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = tempfile.mkdtemp(prefix="vsadmin-audit-repos-")
os.environ["VSVSN_TEMPLATE_DIRS"] = ""

import config  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))


REPO_ENCODED = "24006_DEM.GJ.SZ002_%e9%87%91%e5%b1%9e%e6%9d%bf"
REPO_DECODED = "24006_DEM.GJ.SZ002_金属板"
PATH_ENCODED = "/4.%E8%BD%AF%E4%BB%B6%E8%AE%BE%E8%AE%A1/a.c"
PATH_DECODED = "/4.软件设计/a.c"


def main() -> int:
    # ---- 单元级解码 -----------------------------------------------------
    check("单层解码", store.decode_url_text(REPO_ENCODED) == REPO_DECODED)
    check("双层解码", store.decode_url_text("%25E8%25BD%25AF") == "软")
    check("中文原样保留", store.decode_url_text("软件设计") == "软件设计")
    check("非法编码不抛错", store.decode_url_text("%E8%BD") == "�")
    check("加号不当空格", store.decode_url_text("a+b") == "a+b")
    # Apache mod_log_config %U 会把非 ASCII 字节写成 \xHH（生产实测 \xe9\x87\x91...）
    check("反斜杠十六进制转义还原中文",
          store.decode_url_text(r"\xe9\x87\x91\xe5\xb1\x9e\xe6\x9d\xbf") == "金属板",
          store.decode_url_text(r"\xe9\x87\x91\xe5\xb1\x9e\xe6\x9d\xbf"))
    check("反斜杠转义大小写均可", store.decode_url_text(r"\xE5\xB1\x9E") == "属")
    check("反斜杠转义与普通文本混排",
          store.decode_url_text(r"/4.\xe8\xbd\xaf\xe4\xbb\xb6/a.c") == "/4.软件/a.c",
          store.decode_url_text(r"/4.\xe8\xbd\xaf\xe4\xbb\xb6/a.c"))
    check("普通文本不受反斜杠影响", store.decode_url_text(r"C:\temp\a.c") == r"C:\temp\a.c")

    # ---- 旧库历史行回填 ------------------------------------------------
    store.init()
    with sqlite3.connect(config.DB_PATH) as conn:
        conn.execute("DELETE FROM meta WHERE key IN ('svn_access_uri_decoded', "
                     "'svn_access_uri_decoded_v2', 'svn_access_uri_decoded_v3')")
        conn.execute(
            "INSERT INTO svn_access(ts, ts_epoch, username, ip, action, method, repo, path, uri, status, bytes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-11-24T13:28:28+08:00", 1790000000.0, "hudan", "192.0.2.16",
             "update /4.%E8%BD%AF%E4%BB%B6%E8%AE%BE%E8%AE%A1/trunk r116",
             "GET", REPO_ENCODED, PATH_ENCODED,
             "/" + REPO_ENCODED + "/!svn/rvr/57" + PATH_ENCODED, 200, 1024),
        )
        conn.execute(
            "INSERT INTO svn_access(ts, ts_epoch, username, ip, action, method, repo, path, uri, status, bytes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-11-24T13:29:00+08:00", 1790000060.0, "hudan", "192.0.2.16", "update", "GET",
             "demo-app", "/trunk/README.md", "/demo-app/!svn/rvr/2/trunk/README.md", 200, 64),
        )
        # v2 场景：Apache 把中文按字节转义成字面量 \xHH 入库
        conn.execute(
            "INSERT INTO svn_access(ts, ts_epoch, username, ip, action, method, repo, path, uri, status, bytes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("2026-11-24T13:30:00+08:00", 1790000120.0, "hudan", "192.0.2.16",
             r"update /4.\xe8\xbd\xaf\xe4\xbb\xb6/trunk r3", "GET",
             r"\xe9\x87\x91\xe5\xb1\x9e\xe6\x9d\xbf", r"/4.\xe8\xbd\xaf\xe4\xbb\xb6/b.c",
             r"/\xe9\x87\x91\xe5\xb1\x9e\xe6\x9d\xbf/!svn/rvr/3/4.\xe8\xbd\xaf\xe4\xbb\xb6/b.c",
             200, 128),
        )
    store.init()  # 第二次启动触发一次性回填（percent + \xHH + action 两轮）
    rows = store.list_access_events(size=10)["items"]
    by_repo = {row["repo"]: row for row in rows}
    check("回填仓库名", REPO_DECODED in by_repo, str(list(by_repo)))
    check("回填文件路径", by_repo.get(REPO_DECODED, {}).get("path") == PATH_DECODED,
          str(by_repo.get(REPO_DECODED, {}).get("path")))
    check("回填 URI", (by_repo.get(REPO_DECODED, {}).get("uri") or "").startswith("/" + REPO_DECODED),
          str(by_repo.get(REPO_DECODED, {}).get("uri")))
    check("ASCII 行不受影响", by_repo.get("demo-app", {}).get("path") == "/trunk/README.md")
    check("回填 \\xHH 仓库名", "金属板" in by_repo, str(list(by_repo)))
    check("回填 \\xHH 文件路径", by_repo.get("金属板", {}).get("path") == "/4.软件/b.c",
          str(by_repo.get("金属板", {}).get("path")))
    check("回填 \\xHH URI", "金属板" in (by_repo.get("金属板", {}).get("uri") or ""),
          str(by_repo.get("金属板", {}).get("uri")))
    # v3：SVN-ACTION 里的路径编码（生产验收发现 action 仍显示 %E8）
    check("回填 action 的 %XX 路径", "%E8" not in by_repo.get(REPO_DECODED, {}).get("action", ""),
          str(by_repo.get(REPO_DECODED, {}).get("action")))
    check("回填 action 中文", "软件设计" in by_repo.get(REPO_DECODED, {}).get("action", ""),
          str(by_repo.get(REPO_DECODED, {}).get("action")))
    check("回填 action 的 \\xHH 路径", "软件" in by_repo.get("金属板", {}).get("action", ""),
          str(by_repo.get("金属板", {}).get("action")))

    # 幂等：再次初始化不能重复解码/破坏数据
    store.init()
    again = store.list_access_events(size=10)["items"]
    again_by_repo = {row["repo"]: row for row in again}
    check("回填幂等", again_by_repo.get(REPO_DECODED, {}).get("path") == PATH_DECODED)
    check("回填幂等（\\xHH）", again_by_repo.get("金属板", {}).get("path") == "/4.软件/b.c",
          str(again_by_repo.get("金属板", {}).get("path")))

    # 动作筛选：数据里是 "update /路径 rN"，后端按动词前缀匹配（v0.1.1-rc3）
    filtered_action = store.list_access_events(action="update", size=10)
    check("按动词 update 前缀筛选", filtered_action["total"] == 3, str(filtered_action["total"]))
    exact_action = store.list_access_events(action="update", size=10)["items"]
    check("动作筛选不影响解码后的路径",
          any("软件设计" in (row.get("action") or "") for row in exact_action),
          str([row.get("action") for row in exact_action])[:160])
    check("未知动词筛选为 0",
          store.list_access_events(action="no-such-verb", size=10)["total"] == 0)

    # ---- 汇总与筛选使用解码后的值 --------------------------------------
    summary = store.access_summary(0)
    repos = {item["repo"]: item["count"] for item in summary["repos"]}
    check("汇总按解码仓库名分组", repos.get(REPO_DECODED) == 1, str(repos))
    filtered = store.list_access_events(repo=REPO_DECODED, size=10)
    check("按解码后的仓库名筛选", filtered["total"] == 1, str(filtered["total"]))
    filtered_path = store.list_access_events(path="/4.软件设计", size=10)

    check("按解码后的路径筛选", filtered_path["total"] == 1, str(filtered_path["total"]))

    trace = store.access_user_trace("hudan", days=36500)
    trace_repos = {item["repo"] for item in trace["repos"]}
    check("账号追溯使用解码仓库名", REPO_DECODED in trace_repos, str(trace_repos))

    failed = [(name, detail) for name, ok, detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + ((" — " + detail) if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
