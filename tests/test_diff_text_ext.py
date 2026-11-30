"""UX-09 回归：SVN 标成 binario 的文本文件仍要显示逐行差异。

背景：提交历史“查看与上一版本的差异”页对 .md/.txt/.json/.c 等文本文件偶尔
显示“该文件是二进制文档，无法逐行比较 / Word / Excel / PPT”。原因是 SVN 只
看 svn:mime-type 或字节嗅探，属性缺失/被设成 application/octet-stream 时
`svn diff` 只打印 "Cannot display: file marked as a binary type."。

修复后的行为（backend/app.py）：

* ``_is_text_path_for_diff(path)``：按扩展名判定路径是否属于文本类；
* file-diff 端点先照常 ``svn diff``，若结果是二进制提示且扩展名是文本类，
  用 ``svn diff --force`` 重试；只有强制结果仍不可读时才保留下载卡片；
* 二进制卡片文案改中性：“SVN 将该文件标记为二进制”，不再提 Word/Excel/PPT。

本测试纯临时目录、不依赖 Apache/SVN 服务；有本地 svn/svnadmin（VisualSVN 或
TortoiseSVN）时用临时仓库做一次真实 `--force` 回归，没有就只跑纯函数与静态断言。

Run:  python tests\\test_diff_text_ext.py
Exit: 0 = 全过（允许 SKIP 本机 svn 不可用），1 = 有失败。
"""
from __future__ import annotations

import inspect
import os
import shutil
import subprocess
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

_tmp = Path(tempfile.mkdtemp(prefix="vsadmin-diff-text-"))
for folder in ("data", "repos", "templates"):
    (_tmp / folder).mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_ADMIN_DATA"] = str(_tmp / "data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = str(_tmp / "repos")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(_tmp / "templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
os.environ.pop("VSVSN_ROOT", None)

import app  # noqa: E402
import config  # noqa: E402
import vs  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


# backlog UX-09 点名的扩展名 + 等常见文本/源码后缀，必须是“文本类”。
TEXT_PATHS = [
    "/README.md", "/docs/guide.markdown", "/notes.txt", "/logs/build.log",
    "/config/app.json", "/config/app.yaml", "/config/app.yml", "/data/import.xml",
    "/data/table.csv", "/etc/app.ini", "/etc/app.conf", "/src/main.c",
    "/src/main.h", "/src/main.cpp", "/src/main.hpp", "/src/main.py",
    "/web/app.js", "/web/app.ts", "/src/Main.java", "/src/main.go",
    "/src/Program.cs", "/db/schema.sql", "/deploy/run.sh",
    "/deploy/install.ps1", "/web/index.html", "/web/style.css",
]

BINARY_PATHS = [
    "/docs/安装说明.docx", "/docs/报价.xlsx", "/docs/汇报.pptx",
    "/img/logo.png", "/docs/spec.pdf", "/dist/app.zip", "/bin/tool.exe",
    "/noextension", "/", "", "/docs/archive.7z",
]

BINARY_DIFF = (
    "Index: /docs/README.md\n"
    "===================================================================\n"
    "Cannot display: file marked as a binary type.\n"
    "svn:mime-type = application/octet-stream\n"
)


def _run(args: list[str], cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, cwd=cwd, capture_output=True, timeout=120)


def live_force_diff_checks() -> None:
    """临时 file:// 仓库：验证 --force 能救回被标成二进制的 .md。"""
    # config.SVN 是控制台实际调用的 svn；它不存在时 app 本身也跑不了 diff，
    # 这里只跳过真实链路部分，纯函数/静态断言仍然照跑。
    svn = config.SVN if os.path.isfile(config.SVN) else ""
    svnadmin = config.SVNADMIN if os.path.isfile(config.SVNADMIN) else (shutil.which("svnadmin") or "")
    if not svn or not svnadmin:
        print("SKIP 本机没有 svn/svnadmin，跳过真实 --force diff 回归")
        return
    repo_name = "diff-text-repo"
    repo_dir = Path(config.REPOS_ROOT) / repo_name
    wc = _tmp / "wc"
    try:
        proc = _run([svnadmin, "create", str(repo_dir)])
        check("临时仓库创建成功", proc.returncode == 0, proc.stderr[-200:])
        if proc.returncode != 0:
            return
        uri_base = Path(repo_dir).as_uri()
        proc = _run([svn, "checkout", uri_base, str(wc)])
        check("临时工作副本检出成功", proc.returncode == 0, proc.stderr[-200:])
        if proc.returncode != 0:
            return

        doc = wc / "notes.md"
        doc.write_text("第一行\nline two\n", encoding="utf-8")
        _run([svn, "add", str(doc)])
        # 关键复现条件：文本文件被显式标成二进制 mime-type。
        _run([svn, "propset", "svn:mime-type", "application/octet-stream", str(doc)])
        _run([svn, "commit", "-m", "r1", "--non-interactive", str(wc)])
        doc.write_text("第一行\nline two changed\n追加一行\n", encoding="utf-8")
        proc = _run([svn, "commit", "-m", "r2", "--non-interactive", str(wc)])
        check("第二个版本提交成功", proc.returncode == 0, proc.stderr[-200:])

        # 1) 复现旧行为：普通 diff 只说二进制。
        plain, _ = vs.repo_file_diff(repo_name, 2, "/notes.md")
        check("复现：普通 svn diff 把文本 .md 当成二进制",
              app._diff_is_binary(plain) and "line two changed" not in plain, plain[:160])

        # 2) --force 重试应该拿到真正的逐行差异。
        forced, forced_truncated = app._forced_text_file_diff(repo_name, 2, "/notes.md")
        check("强制 diff 返回可读文本", app._forced_text_readable(forced), forced[:160])
        check("强制 diff 不再有二进制提示", not app._diff_is_binary(forced), forced[:160])
        check("强制 diff 包含新增行", "+line two changed" in forced and "+追加一行" in forced,
              forced[:200])
        check("强制 diff 保留 hunk 头", "@@" in forced and "---" in forced)
        check("强制 diff 未触发截断", forced_truncated is False)
        page = app._diff_page(repo_name, "/notes.md", 2, forced, forced_truncated)
        check("强制后的差异页按行渲染", "line add" in page and "无法逐行比较" not in page,
              page[:200])

        # 3) 真二进制内容 + 文本扩展名：强制结果不可读，保留中性二进制卡片。
        blob = wc / "blob.txt"
        payload = bytes([0, 1, 2, 3, 0, 0, 4, 5, 0, 0, 0, 6, 7, 8, 0, 0, 9, 0, 1, 2])
        blob.write_bytes(payload)
        _run([svn, "add", str(blob)])
        _run([svn, "commit", "-m", "r3 blob", "--non-interactive", str(wc)])
        blob.write_bytes(payload + bytes([0, 0, 255, 0, 0, 0]))
        proc = _run([svn, "commit", "-m", "r4 blob", "--non-interactive", str(wc)])
        check("二进制文件提交成功", proc.returncode == 0, proc.stderr[-200:])
        plain_blob, _ = vs.repo_file_diff(repo_name, 4, "/blob.txt")
        forced_blob, _ = app._forced_text_file_diff(repo_name, 4, "/blob.txt")
        check("复现：二进制内容普通 diff 是二进制提示", app._diff_is_binary(plain_blob))
        check("不可解码内容不被当成可读文本", not app._forced_text_readable(forced_blob),
              forced_blob[:120])
        blob_page = app._diff_page(repo_name, "/blob.txt", 4, plain_blob, False)
        check("不可读时保留中性二进制卡片",
              "SVN 将该文件标记为二进制" in blob_page and "无法逐行比较" in blob_page)
    finally:
        shutil.rmtree(_tmp / "wc", ignore_errors=True)


def main() -> int:
    # ---- 1. 纯函数：文本扩展名判定 -------------------------------------
    for path in TEXT_PATHS:
        check("文本扩展名判定为 True: " + path, app._is_text_path_for_diff(path) is True)
    for path in BINARY_PATHS:
        check("非文本扩展名判定为 False: " + (path or "<empty>"),
              app._is_text_path_for_diff(path) is False)
    check("大写扩展名同样识别", app._is_text_path_for_diff("/SRC/MAIN.PY") is True)
    check("路径不区分分隔符", app._is_text_path_for_diff(r"src\docs\说明.md") is True)
    check("不依赖文件真实存在", app._is_text_path_for_diff("/不存在的/目录/说明.MD") is True)
    check("Office 扩展名不算文本", app._is_text_path_for_diff("/a.docx") is False)

    # ---- 2. 静态断言：端点与差异页确实用了这套逻辑 ----------------------
    diff_src = inspect.getsource(app._diff_page)
    check("_diff_page 使用 _is_text_path_for_diff", "_is_text_path_for_diff" in diff_src)
    check("_diff_page 使用统一二进制判定 _diff_is_binary", "_diff_is_binary" in diff_src)
    endpoint_src = inspect.getsource(app.api_commit_file_diff)
    check("file-diff 端点判定文本扩展名", "_is_text_path_for_diff" in endpoint_src)
    check("file-diff 端点强制文本重试",
          "_forced_text_file_diff" in endpoint_src and "_forced_text_readable" in endpoint_src)
    force_src = inspect.getsource(app._forced_text_file_diff)
    check("强制重试使用 svn diff --force", "--force" in force_src)

    # ---- 3. 二进制卡片文案中文化、去 Word/Excel/PPT ---------------------
    text_page = app._diff_page("repo", "/docs/README.md", 7, BINARY_DIFF, False)
    check("文本文件差异页给出中性说明", "SVN 将该文件标记为二进制" in text_page)
    check("文本文件差异页说明已尝试强制文本比较", "强制按文本比较" in text_page)
    check("文本文件差异页不再提 Word/Excel/PPT",
          not any(word in text_page for word in ("Word", "Excel", "PPT")))
    check("二进制卡片保留下载/技术详情", "下载该版本" in text_page
          and "rev=7" in text_page and "技术详情" in text_page and "Cannot display" in text_page)

    docx_page = app._diff_page("repo", "/docs/安装说明.docx", 25, BINARY_DIFF, False)
    check("Office 二进制页也改中性文案", "SVN 将该文件标记为二进制" in docx_page)
    check("Office 二进制页不再提 Word/Excel/PPT",
          not any(word in docx_page for word in ("Word", "Excel", "PPT")))
    check("Office 二进制页保留无法逐行比较提示", "无法逐行比较" in docx_page)

    normal = app._diff_page("repo", "/a.c", 5, "@@ -1 +1 @@\n-old\n+new\n", False)
    check("普通文本差异页保持原样", "line add" in normal
          and "SVN 将该文件标记为二进制" not in normal)

    # ---- 4. 有本地 svn 时做真实 --force 回归 -----------------------------
    live_force_diff_checks()

    failed = [(name, detail) for name, ok, detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name +
              ((("  [" + detail + "]")) if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    shutil.rmtree(_tmp, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
