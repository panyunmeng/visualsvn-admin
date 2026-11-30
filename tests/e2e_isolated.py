"""Isolated end-to-end verification on this machine.

Starts a throw-away console (source code, temp data dir, temp SVN repos) on a
spare port, then exercises the APIs over HTTP with different identities. It does
not touch the installed console, the live repositories or admin.db.

Covers: role isolation, viewer commit audit (own commits only), template copy
with read-only SVN files, hotcopy/dump backups, diff decoding, URL prefix.

Run: python tests\\e2e_isolated.py
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
VS_BIN = Path(r"C:\Program Files\VisualSVN Server\bin")
SVNADMIN = VS_BIN / "svnadmin.exe"
SVN = VS_BIN / "svn.exe"

FAILS: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail)[:200] + "]") if detail else ""))
    if not ok:
        FAILS.append(name)
    return ok


class Console:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="vsadmin-e2e-"))
        self.repos = self.root / "repos"
        self.data = self.root / "data"
        self.templates = self.root / "templates"
        self.port = self._free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc = None
        self.log = self.data / "console.log"
        self.make_dirs()

    @staticmethod
    def _free_port(start: int = 8130) -> int:
        for port in range(start, start + 40):
            with socket.socket() as sock:
                try:
                    sock.bind(("127.0.0.1", port))
                except OSError:
                    continue
                return port
        raise RuntimeError("没有空闲端口")

    def make_dirs(self):
        for folder in (self.repos, self.data, self.templates):
            folder.mkdir(parents=True, exist_ok=True)
        (self.repos / "htpasswd").write_text("", encoding="ascii")
        (self.data / "bootstrap.json").write_text(
            json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")

    def env(self) -> dict:
        env = dict(os.environ)
        env.update({
            "VSVSN_ADMIN_DATA": str(self.data),
            "VSVSN_REPOS_ROOT": str(self.repos),
            "VSVSN_TEMPLATE_DIRS": str(self.templates),
            "VSVSN_REPO_URL_PREFIX": "ROOT",
            "VSVSN_DIRECT_MODE": "1",
            "VSVSN_ADMIN_HOST": "127.0.0.1",
            "VSVSN_ADMIN_PORT": str(self.port),
            "VSVSN_INDEX_INTERVAL": "30",
            "VSVSN_INDEX_STALE": "1",
            "VSVSN_ADMIN_DEV": "0",
        })
        env.pop("VSVSN_ROOT", None)
        return env

    def start(self):
        self.proc = subprocess.Popen(
            [sys.executable, str(BACKEND / "run.py")],
            cwd=str(BACKEND), env=self.env(),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for _ in range(120):
            if self.proc.poll() is not None:
                break
            try:
                status, _ = self.api("/admin/api/health", "admin")
                if status == 200:
                    return
            except Exception:
                pass
            time.sleep(0.5)
        tail = ""
        if self.log.is_file():
            tail = "\n".join(self.log.read_text(encoding="utf-8", errors="replace").splitlines()[-20:])
        raise RuntimeError("控制台未启动\n" + tail)

    def api(self, path: str, user: str, method: str = "GET", payload=None, expect=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("X-Remote-User", user)
        req.add_header("X-VSVN-Console", "1")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                status, body = resp.status, resp.read()
        except urllib.error.HTTPError as err:
            status, body = err.code, err.read()
        if expect is not None and status != expect:
            raise AssertionError(f"{method} {path} -> {status} (expected {expect}): {body[:300]!r}")
        try:
            return status, json.loads(body.decode("utf-8"))
        except Exception:
            return status, body

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except Exception:
                self.proc.kill()
        for base, _dirs, files in os.walk(self.root):
            for name in files:
                try:
                    os.chmod(os.path.join(base, name), stat.S_IWRITE)
                except OSError:
                    pass
        shutil.rmtree(self.root, ignore_errors=True)


def run(args, timeout=120):
    proc = subprocess.run(args, capture_output=True, timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        raise RuntimeError(f"{args[0]} failed: {proc.stderr.decode('utf-8', 'replace')[:300]}")
    return proc


def set_author(repo: Path, rev: int, author: str):
    tmp = repo / ".author.txt"
    tmp.write_text(author, encoding="ascii")
    run([str(SVNADMIN), "setrevprop", str(repo), "-r", str(rev), "svn:author", str(tmp)])
    tmp.unlink()


def make_repo(root: Path, name: str, commits: list[tuple[str, str]]) -> Path:
    repo = root / name
    run([str(SVNADMIN), "create", str(repo)])
    for index, (author, message) in enumerate(commits, start=1):
        src = root / f"_src_{name}_{index}"
        src.mkdir()
        (src / f"file{index}.txt").write_text(f"line one\nline two {index}\n", encoding="utf-8")
        url = Path(repo).as_uri()
        run([str(SVN), "import", str(src), url, "-m", message, "--non-interactive"])
        set_author(repo, index, author)
        shutil.rmtree(src, ignore_errors=True)
    return repo


def make_template(root: Path) -> Path:
    repo = root / "tpl-ro"
    run([str(SVNADMIN), "create", str(repo)])
    # production templates carry SVN's read-only attribute on these files
    for rel in ("format", os.path.join("db", "format"), os.path.join("db", "revs", "0", "0")):
        os.chmod(repo / rel, stat.S_IREAD)
    return repo


def main():
    console = None
    try:
        console = Console()
        repos_root = console.repos
        make_repo(repos_root, "repoA", [("alice", "a1"), ("bob", "b1"), ("alice", "a2")])
        make_repo(repos_root, "repoB", [("alice", "a3")])
        make_template(console.templates)
        for repo in ("repoA", "repoB"):
            conf = repos_root / repo / "conf"
            (conf / "VisualSVN-SvnAuthz.ini").write_text("[/]\n* = r\n", encoding="utf-8")

        console.start()

        _, me_admin = console.api("/admin/api/me", "admin", expect=200)
        check("隔离实例：管理员身份", me_admin.get("role") == "superadmin", me_admin.get("role"))
        _, me_alice = console.api("/admin/api/me", "alice", expect=200)
        check("隔离实例：普通账号身份", me_alice.get("role") == "viewer", me_alice.get("role"))
        check("仓库 URL 前缀为根路径", me_admin.get("repo_url_prefix") == "", me_admin.get("repo_url_prefix"))

        # Wait for the first index scan to pick up the four commits.
        day = ""
        for _ in range(60):
            _, dates = console.api("/admin/api/commits/dates", "admin")
            if dates.get("items"):
                day = dates["items"][0]["day"]
                break
            time.sleep(1)
        check("索引已收录提交", bool(day), day)

        _, alice_all = console.api(f"/admin/api/commits?date={day}", "alice", expect=200)
        _, alice_spoof = console.api(f"/admin/api/commits?date={day}&author=bob", "alice", expect=200)
        _, admin_bob = console.api(f"/admin/api/commits?date={day}&author=bob", "admin", expect=200)
        check("普通账号只看到自己的提交",
              alice_all.get("total") == 3 and {i["author"] for i in alice_all.get("items", [])} == {"alice"},
              alice_all.get("total"))
        check("普通账号无法通过 author 参数越权",
              alice_spoof.get("total") == 3 and {i["author"] for i in alice_spoof.get("items", [])} == {"alice"},
              alice_spoof.get("total"))
        check("管理员仍可按作者筛选", admin_bob.get("total") == 1, admin_bob.get("total"))
        check("普通账号汇总只含本人",
              [a["author"] for a in alice_all.get("summary", {}).get("authors", [])] == ["alice"],
              alice_all.get("summary", {}).get("authors"))
        _, alice_dates = console.api("/admin/api/commits/dates", "alice", expect=200)
        check("普通账号日期列表只统计本人",
              bool(alice_dates.get("items")) and alice_dates["items"][0]["commits"] == 3,
              alice_dates.get("items"))

        # Role boundaries that must stay closed.
        for path in ("/admin/api/users", "/admin/api/system", "/admin/api/audit"):
            status, _ = console.api(path, "alice")
            check(f"普通账号不能访问 {path}", status == 403, status)

        # Template copy with read-only template files (v67 regression).
        status, created = console.api("/admin/api/repos", "admin", method="POST",
                                      payload={"name": "from-tpl", "template": "tpl-ro"})
        check("只读模板可用于建库", status == 200 and created.get("ok") is True,
              f"{status} {created if status != 200 else ''}")
        leftovers = [p.name for p in repos_root.iterdir() if p.name.startswith(".tplrepo-")]
        check("模板复制无临时目录残留", not leftovers, leftovers)
        check("新仓库目录已生成", (repos_root / "from-tpl" / "format").is_file())

        # Delete -> recycle -> restore (recycle lives on a different drive in
        # production; the isolated run exercises the same API path).
        status, deleted = console.api("/admin/api/repos/from-tpl", "admin", method="DELETE",
                                      payload={"reason": "e2e recycle"})
        check("删除仓库进入回收站", status == 200 and deleted.get("ok") is True, status)
        _, recycle = console.api("/admin/api/recycle", "admin", expect=200)
        rid = next((item["id"] for item in recycle.get("items", [])
                    if item.get("name") == "from-tpl"), "")
        check("回收站记录已生成", bool(rid), rid)
        status, restored = console.api(f"/admin/api/recycle/{rid}/restore", "admin", method="POST")
        check("从回收站恢复仓库", status == 200 and (repos_root / "from-tpl" / "format").is_file(),
              f"{status} {restored}")
        # put it back into the recycle for the rest of the flow (repo count stable)
        console.api("/admin/api/repos/from-tpl", "admin", method="DELETE",
                    payload={"reason": "e2e cleanup"})

        # Diff decoding + content.
        _, diff = console.api("/admin/api/repos/repoA/commits/1/diff", "admin", expect=200)
        text = str(diff.get("diff") or "")
        check("差异包含文件头", "Index:" in text and "repoA" not in text.splitlines()[0])
        check("差异包含新增行", "+line one" in text)

        # Backups: hotcopy + dump, both verified by their jobs.
        for kind in ("hotcopy", "dump"):
            _, started = console.api("/admin/api/backups", "admin", method="POST",
                                     payload={"repo": "repoA", "kind": kind})
            job_id = (started.get("job") or {}).get("id")
            ok = False
            record = {}
            for _ in range(120):
                _, job = console.api(f"/admin/api/jobs/{job_id}", "admin")
                state = (job.get("job") or {}).get("status")
                if state in ("ok", "error"):
                    ok = state == "ok"
                    record = (job.get("job") or {}).get("result") or {}
                    break
                time.sleep(0.5)
            check(f"{kind} 备份完成", ok, record.get("id"))
            check(f"{kind} 备份已校验", bool(record.get("verified_at")), record.get("verified_at"))
        _, backups = console.api("/admin/api/backups", "admin", expect=200)
        check("备份列表可读", len(backups.get("items") or []) >= 2, len(backups.get("items") or []))

        check("隔离实例无未处理异常", not FAILS)
    except Exception as exc:
        check("隔离 E2E 执行", False, repr(exc))
        raise
    finally:
        if console:
            console.stop()

    print(f"\n{len(FAILS)} failure(s)")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
