"""revprop 钩子授权链路回归（按 SVN 用户名查控制台，而不是钩子进程身份）。

背景：生产走 HTTP 时钩子由 VisualSVN 服务账户（如 NetworkService）执行，
进程身份与真实 SVN 用户无关，`IsInRole('Administrators')` 会把所有人判错。
守卫改为 `-AuthMode console`：带 worker token 调控制台
`/admin/api/audit/revprop/whoami?user=<SVN 用户>`，按返回的 is_admin 放行/拒绝；
控制台不可达时 fail-closed。

跑法：python tests/test_revprop_guard_auth.py（需 Windows + powershell.exe）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GUARD = ROOT / "deploy" / "revprop-guard.ps1"
INSTALLER = ROOT / "deploy" / "install-revprop-hook.ps1"

PASSED = 0
FAILED = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"PASS {name}")
    else:
        FAILED += 1
        print(f"FAIL {name} :: {detail}")


def run_guard(data: Path, console: str, user: str, *extra: str) -> tuple[int, str]:
    env = dict(os.environ)
    for name in ("VSVSN_QUALITY_WORKER_TOKEN", "VSVSN_QUALITY_WORKER_TOKEN_FILE",
                 "VSVSN_REVPROP_AUDIT_LOG"):
        env.pop(name, None)
    env["VSVSN_ADMIN_DATA"] = str(data)
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-File", str(GUARD), "-RepoPath", "repo-x", "-Revision", "3",
           "-User", user, "-PropName", "svn:log", "-Action", "M",
           "-DataDir", str(data), "-ConsoleUrl", console, *extra]
    proc = subprocess.run(cmd, capture_output=True, timeout=90, stdin=subprocess.DEVNULL, env=env)
    out = ((proc.stdout or b"") + (proc.stderr or b"")).decode("utf-8", "replace")
    return proc.returncode, out


class FakeConsole:
    """最小控制台：GET whoami 按事先给定的 is_admin 回答，POST 收上报。"""

    def __init__(self, is_admin: bool, status: int = 200):
        self.is_admin = is_admin
        self.status = status
        self.paths: list[str] = []
        self.headers: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                outer.paths.append(self.path)
                outer.headers.append(dict(self.headers))
                body = json.dumps({"ok": True, "user": "alice", "role": "admin" if outer.is_admin else "viewer",
                                   "is_admin": outer.is_admin}).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                outer.paths.append(self.path)
                self.rfile.read(length)
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def main() -> int:
    check("revprop-guard.ps1 存在", GUARD.is_file())
    text = GUARD.read_text(encoding="utf-8-sig")
    check("守卫有 console/local 两种授权模式", "AuthMode" in text and "ValidateSet('console', 'local')" in text)
    check("守卫按用户名查 whoami 端点", "/admin/api/audit/revprop/whoami?user=" in text)
    check("守卫在控制台不可达时 fail-closed（Deny）", "fail-closed" in text)
    check("守卫允许修订作者本人改写（AllowAuthorSelf）", "AllowAuthorSelf" in text and "Get-RevisionAuthor" in text)
    check("Deny 同时写 stderr（SVN 客户端可读）", "[Console]::Error.WriteLine" in text)
    inst = INSTALLER.read_text(encoding="utf-8-sig")
    check("安装器生成的 .cmd 带 -AuthMode（默认 console）与 -ConsoleUrl",
          "$AuthMode" in inst and "AuthMode = 'console'" in inst and "-ConsoleUrl" in inst)

    data = Path(tempfile.mkdtemp(prefix="revprop-auth-"))
    try:
        (data / "quality-worker-token.txt").write_text("token-auth-test\r\n", encoding="utf-8-sig")

        # 1) 管理员 -> 放行，且带 token 头
        c1 = FakeConsole(is_admin=True)
        try:
            code, out = run_guard(data, c1.url, "alice")
            check("管理员用户放行（exit 0）", code == 0, out[-300:])
            check("whoami 请求带 X-Quality-Worker-Token",
                  bool(c1.headers) and c1.headers[0].get("X-Quality-Worker-Token") == "token-auth-test",
                  c1.headers[:1])
            check("whoami 查询用户名为 alice", bool(c1.paths) and "user=alice" in c1.paths[0], c1.paths)
            audit = (data / "logs" / "revprop-audit.log").read_text(encoding="utf-8", errors="replace")
            check("放行写审计（JSON 行含 actor/repo）", "\"actor\"" in audit and "alice" in audit and "repo-x" in audit, audit[-200:])
        finally:
            c1.close()

        # 2) 非管理员 -> 拒绝
        c2 = FakeConsole(is_admin=False)
        try:
            code, out = run_guard(data, c2.url, "bob")
            check("非管理员被拒（exit 1）", code == 1, out[-300:])
            check("拒绝原因含\"不是控制台管理员\"", "不是控制台管理员" in out, out[-300:])
        finally:
            c2.close()

        # 2b) 非管理员、但他是该修订作者 -> 放行（恢复公司旧策略），审计 authz=author
        c2b = FakeConsole(is_admin=False)
        try:
            code, out = run_guard(data, c2b.url, "alice", "-RevisionAuthorOverride", "alice")
            check("作者本人（非管理员）可改写（exit 0）", code == 0, out[-300:])
            audit2 = (data / "logs" / "revprop-audit.log").read_text(encoding="utf-8", errors="replace")
            check("作者改写审计标记 authz=author", '"authz":"author"' in audit2.replace(" ", ""), audit2[-300:])
        finally:
            c2b.close()

        # 2c) 非管理员、也不是作者 -> 拒绝
        c2c = FakeConsole(is_admin=False)
        try:
            code, out = run_guard(data, c2c.url, "alice", "-RevisionAuthorOverride", "bob")
            check("非管理员且非作者被拒（exit 1）", code == 1, out[-300:])
        finally:
            c2c.close()

        # 3) 控制台不可达 -> fail-closed 拒绝
        code, out = run_guard(data, "http://127.0.0.1:9", "alice")
        check("控制台不可达时 fail-closed（exit 1）", code == 1, out[-300:])
        check("不可达原因写明 fail-closed", "fail-closed" in out, out[-300:])

        # 4) 非 svn:log 属性直接拒绝（不需要询问控制台）
        c4 = FakeConsole(is_admin=True)
        try:
            env = dict(os.environ)
            cmd = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                   "-File", str(GUARD), "-RepoPath", "repo-x", "-Revision", "3",
                   "-User", "alice", "-PropName", "svn:author", "-Action", "M",
                   "-DataDir", str(data), "-ConsoleUrl", c4.url]
            proc = subprocess.run(cmd, capture_output=True, timeout=90, stdin=subprocess.DEVNULL, env=env)
            check("非 svn:log 被拒且不询问控制台",
                  proc.returncode == 1 and not c4.paths, (proc.returncode, c4.paths))
        finally:
            c4.close()

        # 5) local 模式仍可用（DirectMode/file:// 场景）
        # 用 -AdminGroup Users 让"当前 Windows 用户属于该组"成立（宿主机未提权时也能验证 local 路径）
        code, out = run_guard(data, "http://127.0.0.1:9", "alice", "-AuthMode", "local", "-AdminGroup", "Users")
        check("local 模式按 Windows 组成员判定（Users 组 exit 0，不询问控制台）", code == 0, out[-300:])
    finally:
        import shutil
        shutil.rmtree(data, ignore_errors=True)

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
