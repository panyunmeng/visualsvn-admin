"""全库文件名/路径索引（rc22）：svnlook 本地遍历、单仓全量重建、只读搜索。

设计见 docs/file-search-design.md。要点：
* 数据来源是 `svnlook tree --full-paths <repo>`（本地 FSFS，只读，不经过 HTTP、不需要认证）；
* 增量策略：先 `svnlook youngest`，未变化跳过；变化则整仓重建（不做差量补丁）；
* 纯逻辑：runner 可注入，便于单测；store 负责表读写；app 层负责权限过滤与后台线程。
* 子进程统一走 `svn_local.run_svnlook`：svnlook 的 ANSI argv 转换受“继承的
  控制台输出码页”影响，UTF-8 控制台（65001）下中文仓路径会 E720003 失败；
  用 CREATE_NO_WINDOW 脱离控制台后改按系统 ACP(936) 解释，稳定可用。
"""
from __future__ import annotations

import json
import os
import threading
import time

import config
import store
import svn_local

PROGRESS_KEY = "file_index_progress"
LAST_RUN_KEY = "file_index_last_run"
BOOTSTRAP_KEY = "file_index_bootstrapped"
SEARCH_FETCH_LIMIT = 2000
_REBUILD_LOCK = threading.Lock()
_RUNNING = {"running": False}


def svnlook_path() -> str:
    return (os.environ.get("VSVSN_SVNLOOK")
            or os.path.join(config.VS_ROOT, "bin", "svnlook.exe"))


def _decode(data: bytes) -> str:
    """svnlook 在中文 Windows 上的输出可能是 UTF-8 或本地代码页，两种都接受。"""
    return svn_local.decode_output(data)


def default_runner(args: list[str], timeout: int = 120) -> str:
    result = svn_local.run_svnlook(svnlook_path(), args, timeout=timeout)
    if result.returncode != 0:
        message = _decode(result.stderr or b"").strip()[:200]
        raise RuntimeError(message or "svnlook 退出码 %d" % result.returncode)
    return _decode(result.stdout or b"")


def parse_tree(text: str, repo: str, revision: int = 0) -> list[dict]:
    """解析 `svnlook tree --full-paths`：以 / 结尾是目录，其余是文件。"""
    rows = []
    for line in str(text or "").splitlines():
        item = line.rstrip("\r")
        if not item.strip():
            continue
        kind = "dir" if item.endswith("/") else "file"
        path = "/" + item.strip("/")
        if path == "/":
            continue
        name = path.rsplit("/", 1)[-1]
        if not name:
            continue
        rows.append({"repo": repo, "path": path, "name": name, "kind": kind,
                     "size": 0, "revision": int(revision or 0)})
    return rows


def repo_youngest(repo: str, runner=None) -> int:
    runner = runner or default_runner
    output = runner(["youngest", vs_repo_path(repo)])
    text = str(output or "").strip().splitlines()
    return int(text[-1]) if text and text[-1].strip().isdigit() else 0


def vs_repo_path(repo: str) -> str:
    import vs

    return vs.repo_path(repo)


def build_repo(repo: str, force: bool = False, runner=None) -> dict:
    """单仓索引：youngest 未变则跳过；否则整仓重建。失败写 meta.error，不抛给整轮。"""
    runner = runner or default_runner
    meta = store.file_index_meta().get(repo) or {}
    try:
        youngest = repo_youngest(repo, runner)
    except Exception as exc:
        store.set_file_index_error(repo, str(exc))
        return {"repo": repo, "status": "error", "rows": 0, "error": str(exc)[:200]}
    if not force and meta and int(meta.get("youngest_rev") or 0) == youngest \
            and not meta.get("error"):
        return {"repo": repo, "status": "skipped", "rows": int(meta.get("row_count") or 0),
                "youngest": youngest}
    try:
        tree = runner(["tree", "--full-paths", vs_repo_path(repo)])
        rows = parse_tree(tree, repo, youngest)
        store.replace_file_index(repo, rows, youngest, error="")
        return {"repo": repo, "status": "indexed", "rows": len(rows),
                "youngest": youngest}
    except Exception as exc:
        store.set_file_index_error(repo, str(exc))
        return {"repo": repo, "status": "error", "rows": 0, "youngest": youngest,
                "error": str(exc)[:200]}


def _write_progress(data: dict) -> None:
    store.set_meta(PROGRESS_KEY, json.dumps(data, ensure_ascii=False))


def read_progress() -> dict:
    raw = store.get_meta(PROGRESS_KEY, "") or ""
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    data.setdefault("running", False)
    data.setdefault("total", 0)
    data.setdefault("done", 0)
    data.setdefault("rows", 0)
    return data


def is_running() -> bool:
    with _REBUILD_LOCK:
        return bool(_RUNNING["running"])


def rebuild(names: list[str] | None = None, force: bool = False,
            runner=None, progress=None) -> dict:
    """整轮索引（可重入保护）：逐仓 build_repo；同一时间只允许一轮。"""
    if names is None:
        import vs

        names = sorted(vs.list_repo_names())
    names = list(names)
    with _REBUILD_LOCK:
        if _RUNNING["running"]:
            return {"started": False, "reason": "running", "total": len(names),
                    "results": []}
        _RUNNING["running"] = True
    started_at = time.time()
    results = []
    total_rows = 0
    try:
        _write_progress({"running": True, "total": len(names), "done": 0, "rows": 0,
                         "current": "", "started_at": started_at})
        for index, name in enumerate(names, 1):
            result = build_repo(name, force=force, runner=runner)
            results.append(result)
            total_rows += int(result.get("rows") or 0)
            _write_progress({"running": True, "total": len(names), "done": index,
                             "rows": total_rows, "current": name,
                             "started_at": started_at,
                             "errors": sum(1 for item in results
                                           if item.get("status") == "error")})
            if progress:
                try:
                    progress(index, len(names), name, total_rows)
                except Exception:
                    pass
        summary = {
            "started": True, "force": force, "total": len(names),
            "indexed": sum(1 for item in results if item.get("status") == "indexed"),
            "skipped": sum(1 for item in results if item.get("status") == "skipped"),
            "errors": sum(1 for item in results if item.get("status") == "error"),
            "rows": total_rows, "elapsed_ms": round((time.time() - started_at) * 1000),
            "results": results,
        }
        _write_progress({"running": False, **{key: summary[key] for key in
                                              ("total", "indexed", "skipped", "errors",
                                               "rows", "elapsed_ms")},
                         "finished_at": time.time()})
        store.set_meta(LAST_RUN_KEY, store.now())
        store.set_meta(BOOTSTRAP_KEY, "1")
        return summary
    finally:
        with _REBUILD_LOCK:
            _RUNNING["running"] = False


def index_status() -> dict:
    stats = store.file_index_stats()
    progress = read_progress()
    try:
        import vs

        total_repos = len(vs.list_repo_names())
    except Exception:
        total_repos = 0
    return {**stats, "total_repos": total_repos,
            "last_run": store.get_meta(LAST_RUN_KEY, "") or "",
            "bootstrap_done": store.get_meta(BOOTSTRAP_KEY, "") == "1",
            "progress": progress,
            "running": is_running() or bool(progress.get("running"))}


def search(query: str, ext: str = "", repo_pattern: str = "", page: int = 1,
           size: int = 50, allowed: set[str] | None = None,
           path_allowed=None) -> dict:
    """搜索 + 权限过滤。

    ``allowed`` 是账户可读仓库集合（None=全部，superadmin）；``path_allowed(repo, path)``
    做路径级过滤（rc21 permission_engine）。SQL 先取上限 2000 行，过滤后分页；返回
    ``raw_matches``（过滤前命中数）与 ``filtered_by_permission`` 便于排查“为什么搜不到”。
    """
    needle = str(query or "").strip()
    if not needle:
        raise ValueError("q 不能为空")
    page = max(1, int(page or 1))
    size = max(1, min(int(size or 50), 200))
    result = store.search_file_index(needle, ext=ext, repo_pattern=repo_pattern,
                                     allowed=allowed, page=1, size=size,
                                     fetch_limit=SEARCH_FETCH_LIMIT)
    raw_total = int(result.get("raw_total") or 0)
    rows = list(result.get("items") or [])
    dropped = 0
    if path_allowed is not None:
        kept = []
        for row in rows:
            try:
                permitted = path_allowed(row["repo"], row["path"])
            except Exception:
                permitted = False
            if permitted:
                kept.append(row)
            else:
                dropped += 1
        rows = kept
    start = (page - 1) * size
    page_rows = rows[start:start + size]
    return {"items": page_rows, "raw_matches": raw_total, "total": len(rows),
            "page": page, "size": size,
            "pages": max(1, (len(rows) + size - 1) // size),
            "filtered_by_permission": bool(dropped) or len(rows) < raw_total,
            "capped": raw_total > SEARCH_FETCH_LIMIT}
