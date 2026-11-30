"""Repository file browser must enforce path-level SVN authz.

The console runs svn as SYSTEM, so backend path gates (not svn) are the only
place that stops a viewer from reading /secret or a partial user from browsing
outside the granted subtree. This test builds a temp repo with an authz matrix
and calls the real API functions.

Run: python tests\\test_repo_browse.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import traceback

ROOT = tempfile.mkdtemp(prefix="vsadmin-browse-")
os.environ["VSVSN_ADMIN_DATA"] = os.path.join(ROOT, "data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = os.path.join(ROOT, "repos")
os.environ["VSVSN_TEMPLATE_DIRS"] = os.path.join(ROOT, "templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import config  # noqa: E402
import vs  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


try:
    os.makedirs(config.REPOS_ROOT, exist_ok=True)
    repo = os.path.join(config.REPOS_ROOT, "repoX")
    subprocess.run([config.SVNADMIN, "create", repo], check=True, capture_output=True)
    tree = os.path.join(ROOT, "import")
    os.makedirs(os.path.join(tree, "trunk"))
    os.makedirs(os.path.join(tree, "secret"))
    with open(os.path.join(tree, "trunk", "readme.md"), "w", encoding="utf-8") as fh:
        fh.write("# hello\nsecret answer is 42\n")
    with open(os.path.join(tree, "secret", "key.txt"), "w", encoding="utf-8") as fh:
        fh.write("TOP SECRET\n")
    with open(os.path.join(tree, "trunk", "logo.bin"), "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n\x00\x00binary")
    subprocess.run([config.SVN, "import", tree, "file:///" + repo.replace("\\", "/"),
                    "-m", "seed"], check=True, capture_output=True)

    # [/] readable; /secret denied; /trunk writable for alice.
    vs.write_authz("repoX", "[/]\n* = r\n\n[/secret]\n* = none\n\n[/trunk]\nalice = rw\n")

    import app as appmod  # noqa: E402

    # Real path gate: alice has root read but /secret is denied.
    appmod.current_user = lambda: "alice"
    appmod.role_of = lambda user: "viewer"
    appmod._ensure_visible = lambda name: None
    appmod._access_at = appmod.__dict__["_access_at"]  # keep real implementation

    def api_call(kind, path, revision=None):
        with appmod.app.test_request_context(
                f"/admin/api/repos/repoX/{kind}?path={path}" +
                (f"&rev={revision}" if revision else "")):
            fn = appmod.api_repo_tree.__wrapped__ if kind == "tree" else appmod.api_repo_file.__wrapped__
            return fn("repoX").get_json()

    def blocked(kind, path, allow_400=False):
        try:
            api_call(kind, path)
            return False
        except appmod.ApiError as exc:
            return exc.status == 403 or (allow_400 and exc.status == 400)

    root = api_call("tree", "/")
    names = {item["name"] for item in root["items"]}
    check("根目录可列出 trunk/secret 名称", {"trunk", "secret"} <= names, names)
    cn_name = "26238_slk.gj.dc320_东炜20v无刷电锤"
    vs.create_repo(cn_name)
    check("中文仓库名可创建（svnadmin ASCII staging）", vs.repo_exists(cn_name), cn_name)
    check("拒绝列出 /secret 目录", blocked("tree", "/secret"))
    check("拒绝读取 /secret/key.txt", blocked("file", "/secret/key.txt"))

    file_data = api_call("file", "/trunk/readme.md")
    check("允许读取 /trunk/readme.md", "secret answer is 42" in file_data["text"], file_data["text"][:40])
    binary = api_call("file", "/trunk/logo.bin")
    check("二进制文件被标记", binary["binary"] is True and binary["text"] == "", binary)

    # Partial user: only /trunk is granted; root must not be browsable.
    vs.write_authz("repoX", "[/]\n* = none\n\n[/trunk]\nbob = r\n")
    appmod.current_user = lambda: "bob"
    appmod._access_at = appmod.__dict__["_access_at"]
    check("部分用户拒绝浏览根目录", blocked("tree", "/"))
    check("部分用户拒绝 /secret", blocked("tree", "/secret"))
    check("部分用户允许进入 /trunk", "readme.md" in {i["name"] for i in api_call("tree", "/trunk")["items"]})
    check("部分用户允许读取 /trunk/readme.md", "hello" in api_call("file", "/trunk/readme.md")["text"])
    check("路径穿越被拒绝", blocked("tree", "/../secret", allow_400=True))

    # Error messages must not leak the server repos root (file:///D:/SVNRepo/...).
    def error_message(kind, path):
        try:
            api_call(kind, path)
        except appmod.ApiError as exc:
            return str(exc)
        return ""

    dir_err = error_message("file", "/trunk")
    check("目录当文件预览返回友好提示", "目录" in dir_err and "file:///" not in dir_err and "D:\\" not in dir_err,
          dir_err)
    missing_err = error_message("tree", "/nonexistent-xyz")
    check("不存在路径返回友好提示且不泄露服务器路径",
          ("不存在" in missing_err or "无权" in missing_err) and "svn:" not in missing_err and "D:\\" not in missing_err,
          missing_err)

    def response(kind, path, revision=None):
        with appmod.app.test_request_context(
                f"/admin/api/repos/repoX/{kind}?path={path}" +
                (f"&rev={revision}" if revision else "")):
            if kind == "preview":
                return appmod.api_repo_preview.__wrapped__("repoX")
            if kind == "download":
                return appmod.api_repo_download.__wrapped__("repoX")
            if kind == "raw":
                return appmod.api_repo_raw.__wrapped__("repoX")
            if kind == "diff":
                return appmod.api_commit_file_diff.__wrapped__("repoX", 1)
        return None

    preview = response("preview", "/trunk/readme.md")
    preview_text = preview.get_data(as_text=True)
    check("文本文件新页面预览", "secret answer is 42" in preview_text and "下载文件" in preview_text,
          len(preview_text))
    raw = response("raw", "/trunk/readme.md")
    check("raw 文件内容可下载", b"secret answer is 42" in raw.data, len(raw.data))
    download = response("download", "/trunk/readme.md")
    check("文件下载附件", b"secret answer is 42" in download.data, len(download.data))
    folder = response("download", "/trunk")
    folder.direct_passthrough = False
    check("目录下载为 zip", folder.data[:2] == b"PK", folder.data[:20])
    diff_page = response("diff", "/trunk/readme.md")
    diff_text = diff_page.get_data(as_text=True)
    check("历史文件差异新页面", "提交差异" in diff_text and "secret answer is 42" in diff_text,
          len(diff_text))

    def forbidden_page(kind, path):
        try:
            response(kind, path)
            return False
        except appmod.ApiError as exc:
            return exc.status == 403

    check("越权文件不能预览", forbidden_page("preview", "/secret/key.txt"))
    check("越权文件不能下载", forbidden_page("download", "/secret/key.txt"))
    check("越权文件差异被拒绝", forbidden_page("diff", "/secret/key.txt"))
finally:
    shutil.rmtree(ROOT, ignore_errors=True)

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'ALL PASSED'}")
sys.exit(1 if FAILS else 0)
