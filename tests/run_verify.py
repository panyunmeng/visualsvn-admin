"""Reproducible end-to-end verification for the VisualSVN Admin Console.

Drives a real headless Edge through the console as a superadmin and as an
ordinary SVN user, and checks the same backend invariants through the API.

Usage (from an elevated shell; needs the console + VisualSVN service running):

    $env:VSVSN_TEST_ADMIN_USER = "svnadmin"
    $env:VSVSN_TEST_ADMIN_PASS = "<password>"
    $env:VSVSN_TEST_VIEWER_USER = "alice"
    $env:VSVSN_TEST_VIEWER_PASS = "<password>"
    python tests\\run_verify.py

Exit code 0 means every check passed. Screenshots land in docs\\walk\\.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
import urllib.request
import atexit
import uuid

sys.stdout.reconfigure(encoding="utf-8")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from cdp import Browser  # noqa: E402

atexit.register(lambda: [p.terminate() for p in PROXIES])

ADMIN_USER = os.environ.get("VSVSN_TEST_ADMIN_USER", "svnadmin")
ADMIN_PASS = os.environ.get("VSVSN_TEST_ADMIN_PASS", "")
VIEWER_USER = os.environ.get("VSVSN_TEST_VIEWER_USER", "alice")
VIEWER_PASS = os.environ.get("VSVSN_TEST_VIEWER_PASS", "")
UPSTREAM = os.environ.get("VSVSN_TEST_UPSTREAM", "127.0.0.1:80")
SHOTS = os.environ.get("VSVSN_TEST_SHOTS", os.path.join(os.path.dirname(HERE), "docs", "walk"))
PYTHON = sys.executable
PROXY = os.path.join(HERE, "proxy.py")

RESULTS: list[dict] = []
PROXIES: list = []


def free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append({"step": name, "ok": bool(ok), "detail": str(detail)[:160]})
    print(("PASS " if ok else "FAIL ") + name + ((" | " + detail) if detail else ""), flush=True)
    return bool(ok)


def start_proxy(user: str, password: str) -> int:
    port = free_port()
    env = dict(os.environ)
    env["VSVSN_TEST_UPSTREAM"] = UPSTREAM
    proc = subprocess.Popen([PYTHON, PROXY, str(port), user, password], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    PROXIES.append(proc)
    for _ in range(40):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/admin/api/me", timeout=1)
            return port
        except urllib.error.HTTPError:
            return port
        except Exception:
            time.sleep(0.25)
    return port


def http_code(url: str, timeout: int = 20) -> int:
    proc = subprocess.run(["curl.exe", "-s", "-o", "NUL", "-w", "%{http_code}", "--max-time", str(timeout), url],
                          capture_output=True, text=True)
    try:
        return int((proc.stdout or "0").strip())
    except ValueError:
        return 0


def api(port: int, path: str, method: str = "GET", body: dict | None = None) -> dict:
    args = ["curl.exe", "-s", "--max-time", "120", "-H", "X-VSVN-Console: 1",
            f"http://127.0.0.1:{port}/admin/api{path}"]
    if method != "GET":
        args += ["-X", method, "-H", "Content-Type: application/json", "--data-binary", json.dumps(body or {})]
    proc = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return {}


def purge_archived(port: int, username: str) -> None:
    """Keep the console database tidy: forget the archived hash after test cleanup."""
    api(port, f"/accounts/archived/{username}", "DELETE", {})


def purge_test_archives(port: int) -> None:
    """Catch-all cleanup: forget archived test accounts created by this suite."""
    import fnmatch

    patterns = ("verify*", "selfadv*", "meta*", "scoped*", "off*", "req*", "appr*",
                "parte2e*", "seme2e*", "exp*", "dbg*")
    rows = api(port, "/accounts/archived").get("items", [])
    for row in rows:
        name = str(row.get("username") or "")
        if any(fnmatch.fnmatch(name.lower(), pattern) for pattern in patterns):
            purge_archived(port, name)


def wait_job(port: int, job_id: str, timeout: float = 90.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        job = api(port, f"/jobs/{job_id}").get("job") or {}
        if job.get("status") in ("ok", "done", "error", "failed"):
            return job
        time.sleep(0.5)
    return {}


def wait_text(browser: Browser, needle: str, timeout: float = 25.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if needle in (browser.text("#view") or ""):
            return True
        browser.pump(0.5)
    return False


def cleanup_stale_test_objects(port: int) -> None:
    """Self-heal after a crashed run: remove test repos/accounts/archives left behind."""
    import fnmatch

    repo_patterns = ("verify-*", "verify*", "idrepo*", "appr*", "offrepo*", "parte2e*",
                     "seme2e*", "reqe2e*", "reqexp*", "fast-test*", "dbg-*", "rb-lab*",
                     "ui-off*", "sec-*", "sec6-*", "sec8-*", "leg-*", "atomic-*", "case-*",
                     "gd-*", "pfix-*", "sr-*", "idem-*", "batch-*", "import-*", "remind-lab*")
    user_patterns = ("verify*", "meta*", "scoped*", "selfadv*", "id*", "imp*", "offe2e*",
                     "ext*", "int*", "exp*", "rb-*", "rem-*", "nokind*", "dbg-*", "batch-*",
                     "case*", "gd-*", "pfix-*", "sr-*", "ui-off*", "sec8*")
    try:
        for item in api(port, "/repos?size=300").get("items", []):
            name = str(item.get("name") or "")
            if any(fnmatch.fnmatch(name.lower(), pattern) for pattern in repo_patterns):
                api(port, f"/repos/{name}", "DELETE", {"reason": "stale test data"})
        for item in api(port, "/recycle").get("items", []):
            name = str(item.get("name") or "")
            if any(fnmatch.fnmatch(name.lower(), pattern) for pattern in repo_patterns):
                api(port, f"/recycle/{item['id']}", "DELETE")
        for name in api(port, "/users").get("items", []):
            if any(fnmatch.fnmatch(name.lower(), pattern) for pattern in user_patterns):
                api(port, f"/users/{name}", "DELETE", {"reason": "stale test data"})
                purge_archived(port, name)
        purge_test_archives(port)
    except Exception:
        pass


def main() -> int:
    if not ADMIN_PASS:
        print("缺少 VSVSN_TEST_ADMIN_PASS，无法通过 Apache 认证")
        return 2
    os.makedirs(SHOTS, exist_ok=True)

    suffix = uuid.uuid4().hex[:4]
    repo = f"verify-{suffix}"
    copy_name = f"{repo}-copy"
    user = f"verify{uuid.uuid4().hex[:4]}"
    user_pass = "Verify@12345"
    user_pass2 = "Verify@67890"

    admin_port = start_proxy(ADMIN_USER, ADMIN_PASS)
    viewer_port = start_proxy(VIEWER_USER, VIEWER_PASS) if VIEWER_PASS else 0
    admin = f"http://127.0.0.1:{admin_port}"
    time.sleep(1)
    cleanup_stale_test_objects(admin_port)

    me = api(admin_port, "/me")
    check("管理员身份可用", me.get("role") in ("superadmin", "admin"), me.get("role", ""))
    # normal tests rely on direct purge/cleanup: disable forced review unless a
    # dedicated high-risk block below turns it on temporarily.
    api(admin_port, "/highrisk/config", "PUT", {"enforced": []})

    # ------------------------------------------------------------ UI walk ----
    browser = Browser(port=9400, profile=os.path.join(os.environ.get("TEMP", "."), f"vsadmin-verify-{suffix}"))
    browser.start()
    try:
        view_paths = {"overview": "info", "repos": "repo"}
        for view in ("overview", "repos", "recycle", "audit", "admins", "users", "system",
                     "me", "starred", "grant", "commits", "search", "highrisk",
                     "access-review", "access-audit", "backups", "assets", "lifecycle",
                     "production-import", "handovers", "notices"):
            browser.clear_errors()
            browser.goto(f"{admin}/{view_paths.get(view, view)}", 2.4)
            browser.pump(0.4)
            errors = browser.errors()
            check(f"视图 {view} 无前端错误", not errors, errors[0]["text"][:80] if errors else "")
            if view in ("access-review", "system"):
                try:
                    browser.screenshot(os.path.join(SHOTS, f"f-{view}.png"))
                except Exception:
                    pass

        browser.goto(f"{admin}/requests", 3.0)
        browser.click("[data-act='request-create']")
        check("权限申请弹窗可打开", browser.wait_for("#req-repo", 10), "req-repo")
        browser.eval("var b=document.querySelector('[data-act=modal-close]'); if(b) b.click();")
        browser.goto(f"{admin}/info", 3.0)
        check("管理员可见索引重建入口", browser.wait_for("#vs-index-chip", 12), "index chip")
        viewer_index = api(viewer_port, "/index/status")
        check("普通用户无权重建索引", viewer_index.get("can_refresh") is False,
              str(viewer_index.get("can_refresh")))

        browser.goto(f"{admin}/me", 3.0)
        me_headings = browser.eval(
            "Array.from(document.querySelectorAll('#view .panel-title')).map(function(e){return e.textContent.trim();})")
        me_order = [str(x) for x in (me_headings or [])]
        check("个人中心最近提交在权限列表之前",
              "我最近的提交" in me_order and "我的权限" in me_order
              and me_order.index("我最近的提交") < me_order.index("我的权限"), str(me_order))

        login_page = urllib.request.urlopen(admin + "/login", timeout=30).read().decode("utf-8", "replace")
        check("根路径登录页可直达", "login-screen" in login_page and "login-form" in login_page,
              f"{len(login_page)} bytes")
        check("SVN 路径仍受原生认证保护", http_code("http://127.0.0.1/svn/") == 401)
        browser.goto(f"{admin}/info", 2.5)
        browser.wait_for(".nav-link[data-nav='repos']", 12)
        browser.click(".nav-link[data-nav='repos']")
        browser.pump(1.8)
        clean_path = str(browser.eval("location.pathname") or "")
        clean_hash = str(browser.eval("location.hash") or "")
        check("导航保持干净 URL（无 /admin、无 #）", clean_path == "/repo" and clean_hash == "",
              f"{clean_path}{clean_hash}")
        notices_before = api(admin_port, "/me/notices?state=unread&size=5")
        notice_id = (notices_before.get("items") or [{}])[0].get("id", "")
        marked = api(admin_port, "/me/notices/read", "POST", {"id": notice_id}) if notice_id else {}
        cleared = api(admin_port, "/me/notices/read", "DELETE") if marked else {}
        read_after = api(admin_port, "/me/notices?state=read&size=5")
        check("通知中心可读取未读", (notices_before.get("unread") or 0) >= 1
              and (notices_before.get("items") or []) and all(
                  not item.get("read_at") for item in notices_before.get("items") or []),
              f"unread={notices_before.get('unread')}")
        check("已读通知可清理", marked.get("ok") is True and cleared.get("ok") is True
              and (cleared.get("removed") or 0) >= 1
              and (read_after.get("total") or 0) == 0,
              f"removed={cleared.get('removed')} read_left={read_after.get('total')}")
        browser.goto(f"{admin}/", 3.0)
        root_path = str(browser.eval("location.pathname") or "")
        root_hash = str(browser.eval("location.hash") or "")
        check("根路径登录后进入概览", root_path == "/info" and root_hash == "",
              f"{root_path}{root_hash}")
        browser.goto(f"{admin}/access-audit", 3.0)
        check("访问审计保留策略可显示", browser.wait_for("#audit-retention", 12),
              "retention select")

        # ---------------------------------------------------------- create ----
        templates = api(admin_port, "/templates").get("items", [])
        template = templates[0]["name"] if templates else "empty"
        browser.goto(f"{admin}/admin/#/repos", 3)
        browser.wait_for("[data-act='new-repo']", 20)
        # this VM has no VisualSVN groups: accept the explicit override dialog
        browser.eval("window.confirm = function(){ return true; }")
        browser.click("[data-act='new-repo']")
        if not browser.wait_for("#repo-template", 20):
            detail = (browser.eval("document.body.innerText") or "")[:120].replace("\n", " ")
            check(f"界面建库（模板 {template}）", False, "对话框未就绪: " + detail)
        else:
            browser.fill("#repo-name", repo)
            browser.eval("""(function(){
                var s=document.getElementById('repo-template');
                if (s) { s.value=%s; s.dispatchEvent(new Event('change',{bubbles:true})); }
            })()""" % json.dumps(template))
            browser.eval("""(function(){
                var f = document.querySelector('.modal form');
                if (f) f.requestSubmit();
            })()""")
            browser.pump(2.5)
            submit_note = ((browser.text(".toast") or "") + " / " +
                           str(browser.eval("(document.querySelector('.modal')||{}).innerText" ) or "")).strip()[:140]
            browser.goto(f"{admin}/admin/#/repos?q={repo}", 3)
            created = wait_text(browser, repo, 30)
            detail = "" if created else (submit_note or (browser.text("#view") or "")[:80])
            check(f"界面建库（模板 {template}）", created, detail or repo)

        access = api(admin_port, f"/repos/{repo}/access")
        sections = access.get("sections") or {}
        check("新仓库带权限配置", bool(sections), f"{len(sections)} 段规则")
        cjk_repo = next((row["name"] for row in (api(admin_port, "/repos?size=300").get("items") or [])
                         if "轨道锯" in row["name"]), "")
        pinyin_hits = [row["name"] for row in (api(admin_port, "/repos?size=300&q=guidaoju").get("items") or [])]
        pinyin_search = [row.get("repo") for row in (api(admin_port, "/search?q=guidaoju").get("items") or [])]
        check("拼音搜索可匹配中文仓库", bool(cjk_repo) and cjk_repo in pinyin_hits
              and cjk_repo in pinyin_search,
              f"{cjk_repo} list={len(pinyin_hits)} search={len(pinyin_search)}")

        # ------------------------------------------------------------ copy ----
        browser.goto(f"{admin}/admin/#/repos/{repo}", 3)
        browser.wait_for("[data-act='repo-copy']", 12)
        browser.click("[data-act='repo-copy']")
        browser.wait_for("#copy-name", 8)
        browser.fill("#copy-name", copy_name)
        browser.eval("document.querySelector('.modal form').requestSubmit()")
        browser.pump(1.5)
        check("界面复制仓库", bool(api(admin_port, f"/repos/{copy_name}").get("ok")))

        # ---------------------------------------------------------- delete ----
        api(admin_port, f"/repos/{copy_name}", "DELETE", {"reason": "verify cleanup"})
        recycled = [x for x in api(admin_port, "/recycle").get("items", []) if x["name"] == copy_name]
        check("删除进入回收站", bool(recycled), recycled[0]["id"] if recycled else "")
        if recycled:
            restored = api(admin_port, f"/recycle/{recycled[0]['id']}/restore", "POST")
            check("回收站恢复", bool(restored.get("ok")), restored.get("name", ""))
            api(admin_port, f"/repos/{copy_name}", "DELETE", {"reason": "verify cleanup"})
            for item in api(admin_port, "/recycle").get("items", []):
                if item["name"] == copy_name:
                    api(admin_port, f"/recycle/{item['id']}", "DELETE")

        # ----------------------------------------------------- grant rules ----
        api(admin_port, f"/repos/{repo}/access/rules", "POST",
            {"path": "/", "account": VIEWER_USER, "access": "r"})
        sections = api(admin_port, f"/repos/{repo}/access").get("sections", {})
        check("单库授权写入成功", sections.get("/", {}).get(VIEWER_USER) == "r")

        history = api(admin_port, f"/repos/{repo}/authz/history")
        check("权限变更历史可读", bool(history.get("versions")), f"{len(history.get('versions') or [])} 个版本")
        if history.get("versions"):
            api(admin_port, f"/repos/{repo}/authz/restore", "POST", {"id": history["versions"][0]["id"]})
            after = api(admin_port, f"/repos/{repo}/access").get("sections", {})
            check("权限可一键恢复", VIEWER_USER not in (after.get("/") or {}), VIEWER_USER)

        batch = api(admin_port, "/repos/batch/access", "POST",
                    {"repos": [repo], "account": VIEWER_USER, "access": "r", "path": "/"})
        check("批量授权接口", batch.get("applied") == [repo], batch.get("failed"))

        # ------------------------------------------------------ hardening ----
        system = api(admin_port, "/system")
        check("系统告警字段可读", isinstance(system.get("warnings"), list), f"{len(system.get('warnings') or [])} 条")
        bad_group = api(admin_port, f"/repos/{repo}/access/rules", "POST",
                        {"path": "/", "account": "@no-such-group-e2e", "access": "r"})
        check("未知分组授权被拒绝", not bad_group.get("ok") and "不存在" in bad_group.get("error", ""))
        rename = api(admin_port, "/accounts/" + ADMIN_USER + "/display-name", "PUT",
                     {"display_name": "should-not-work"})
        name_write = api(admin_port, "/accounts/" + ADMIN_USER + "/display-name", "PUT", {"display_name": "超级管理员"})
        check("显示名接口可写", name_write.get("ok") is True and name_write.get("display_name") == "超级管理员")
        api(admin_port, "/accounts/" + ADMIN_USER + "/display-name", "PUT", {"display_name": ""})

        # ------------------------------------------------------- freshness ----
        svnmucc = os.environ.get("VSVSN_TEST_SVNmucc", r"C:\Program Files\VisualSVN Server\bin\svnmucc.exe")
        svn_base = os.environ.get("VSVSN_TEST_SVN_URL", "http://127.0.0.1/svn")
        fresh_repo = f"{repo}-fresh"
        api(admin_port, "/repos", "POST", {"name": fresh_repo, "template": "empty",
                                           "grants": [{"account": ADMIN_USER, "access": "rw"}]})
        if os.path.isfile(svnmucc):
            probe = os.path.join(os.environ.get("TEMP", "."), f"vsadmin-probe-{suffix}.txt")
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("freshness probe")
            for _ in range(40):
                before = [x for x in api(admin_port, f"/repos?q={fresh_repo}&size=5").get("items", [])
                          if x["name"] == fresh_repo]
                if before:
                    break
                time.sleep(0.5)
            rev_before = before[0]["revision"] if before else 0
            t0 = time.time()
            commit = subprocess.run([svnmucc, "-m", "freshness probe", "-U", f"{svn_base}/{fresh_repo}",
                                     "--username", ADMIN_USER, "--password", ADMIN_PASS,
                                     "--non-interactive", "--no-auth-cache",
                                     "put", probe, "freshness-probe.txt"], capture_output=True)
            commit_error = (commit.stderr or b"").decode("utf-8", "replace")[:120]
            seen, waited = 0, 0.0
            deadline = time.time() + 10
            while time.time() < deadline:
                rows = [x for x in api(admin_port, f"/repos?q={fresh_repo}&size=5").get("items", [])
                        if x["name"] == fresh_repo]
                if rows and rows[0]["revision"] > rev_before:
                    seen = rows[0]["revision"]
                    waited = time.time() - t0
                    break
                time.sleep(0.3)
            check("提交后列表在 10 秒内更新版本", seen > rev_before,
                  f"r{rev_before}->r{seen} in {waited:.1f}s {commit_error}")
        else:
            check("提交后列表在 10 秒内更新版本（跳过：未找到 svnmucc）", True, svnmucc)
        api(admin_port, f"/repos/{fresh_repo}", "DELETE", {"reason": "验证清理"})

        # ---------------------------------------------------------- verify ----
        job = api(admin_port, f"/repos/{repo}/verify", "POST").get("job", {})
        job_id = job.get("id", "")
        final = {}
        for _ in range(120):
            final = api(admin_port, f"/jobs/{job_id}").get("job", {})
            if final.get("status") != "running":
                break
            time.sleep(0.7)
        check("异步校验任务完成", final.get("status") == "ok", f"{final.get('done')}/{final.get('total')}")

        # ------------------------------------------------------- commits ----
        commit_days = api(admin_port, "/commits/dates").get("items") or []
        audit_day = (commit_days[0].get("day") if commit_days else time.strftime("%Y-%m-%d"))
        commits_total = 0
        for _ in range(30):
            data = api(admin_port, f"/commits?date={audit_day}&size=5")
            commits_total = data.get("total", 0)
            if commits_total:
                break
            time.sleep(0.5)
        check("管理员可查看提交审计", commits_total > 0,
              f"{commits_total} 条 (day={audit_day})")
        diff_data = api(admin_port, "/repos/agent_skill/commits/1/diff")
        check("提交差异可在控制台查看", diff_data.get("ok") is True
              and "Index:" in (diff_data.get("diff") or ""), str(diff_data.get("error"))[:60])
        browser.goto(f"{admin}/commits?date={audit_day}", 3.0)
        browser.pump(1.0)
        ext_links = browser.eval("document.querySelectorAll('a[href*=\"/!/\"]').length")
        diff_buttons = browser.eval("document.querySelectorAll('[data-act=commit-diff]').length")
        check("提交审计无原生 Web 差异链接", int(ext_links or 0) == 0 and int(diff_buttons or 0) >= 1,
              f"external={ext_links} buttons={diff_buttons}")
        viewer_only = f"vw{uuid.uuid4().hex[:4]}"
        api(admin_port, "/users", "POST", {"username": viewer_only, "password": "Viewer@12345"})
        viewer_as_admin = api(admin_port, "/admins", "POST",
                              {"username": viewer_only, "role": "viewer", "note": "should reject"})
        admins_now = api(admin_port, "/admins").get("items") or []
        check("普通账号不在管理员页重复维护", viewer_as_admin.get("ok") is False
              and all(item.get("role") in ("admin", "superadmin") for item in admins_now),
              str(viewer_as_admin.get("error"))[:60])
        api(admin_port, f"/users/{viewer_only}", "DELETE", {"reason": "e2e cleanup"})
        purge_archived(admin_port, viewer_only)
        if viewer_port:
            check("普通用户无权查看提交审计",
                  http_code(f"http://127.0.0.1:{viewer_port}/admin/api/commits") == 403)

        # ----------------------------------------------------------- audit ----
        audit = api(admin_port, "/audit?actor=" + ADMIN_USER + "&limit=5")
        check("审计筛选返回本人操作", all(row["actor"].lower() == ADMIN_USER.lower()
                                          for row in audit.get("items", [])) and bool(audit.get("items")))

        # ------------------------------------------------------ audit export --
        import urllib.request as _u

        export_url = f"http://127.0.0.1:{admin_port}/admin/api/audit/export?actor={ADMIN_USER}"
        req = _u.Request(export_url)
        req.add_header("Authorization", "Basic " + base64.b64encode(
            f"{ADMIN_USER}:{ADMIN_PASS}".encode()).decode())
        with _u.urlopen(req, timeout=60) as resp:
            exported = resp.read().decode("utf-8-sig", "replace")
        rows = [line for line in exported.splitlines()[1:] if line.strip()]
        check("审计导出按筛选且不截断",
              bool(rows) and all(ADMIN_USER.lower() in line.lower() for line in rows),
              f"{len(rows)} 行")

        # ------------------------------------------------------------ user ----
        api(admin_port, "/users", "POST", {"username": user, "password": user_pass})
        user_port = start_proxy(user, user_pass)
        user_ready = False
        for _ in range(40):
            if http_code(f"http://127.0.0.1:{user_port}/admin/api/me") == 200:
                user_ready = True
                break
            time.sleep(0.25)
        check("普通账户可以直接登录控制台", user_ready)
        profile = api(user_port, "/me/profile")
        check("普通账户有个人中心", profile.get("ok") is True and profile.get("user") == user)

        ui_changed = False
        ub = None
        try:
            ub = Browser(port=9401, profile=os.path.join(os.environ.get("TEMP", "."),
                                                         f"vsadmin-verify-pw-{suffix}"))
            ub.start()
            ub.goto(f"http://127.0.0.1:{user_port}/admin/#/me", 8)
            if ub.wait_for("#pw-form", 25):
                ub.fill("#pw-form input[name=old_password]", user_pass)
                ub.fill("#pw-form input[name=new_password]", user_pass2)
                ub.fill("#pw-form input[name=confirm_password]", user_pass2)
                ub.eval("document.querySelector('#pw-form').requestSubmit()")
                ui_changed = True
                ub.pump(2.5)
        except Exception as exc:
            print(f"  [i] password UI check fell back to API: {str(exc)[:80]}")
        finally:
            if ub is not None:
                try:
                    ub.close()
                except Exception:
                    pass
        if not ui_changed:
            # Fallback keeps the password policy covered when headless Edge stalls.
            api(user_port, "/me/password", "POST",
                {"old_password": user_pass, "new_password": user_pass2})
        new_port = start_proxy(user, user_pass2)
        new_ok = False
        for _ in range(30):
            if http_code(f"http://127.0.0.1:{new_port}/admin/api/me") == 200:
                new_ok = True
                break
            time.sleep(0.3)
        check("改密后新密码生效", new_ok, "ui" if ui_changed else "api fallback")
        check("改密后旧密码失效", http_code(f"http://127.0.0.1:{user_port}/admin/api/me") == 401)
        api(admin_port, f"/users/{user}", "DELETE")

        # --------------------------------------------------------- viewer ----
        if viewer_port:
            vb = Browser(port=9402, profile=os.path.join(os.environ.get("TEMP", "."), f"vsadmin-verify-v-{suffix}"))
            vb.start()
            try:
                vb.goto(f"http://127.0.0.1:{viewer_port}/admin/#/repos", 4)
                vb.wait_for("#view table tbody tr", 15)
                vb.pump(0.5)
                has_delete = bool(vb.eval("!!document.querySelector('[data-act=\"repo-delete\"]')"))
                check("普通用户界面无删除按钮", not has_delete)
                check("普通用户无权访问审计接口",
                      http_code(f"http://127.0.0.1:{viewer_port}/admin/api/audit") == 403)
            finally:
                vb.close()
    finally:
        browser.close()

        # -------------------------------------------------- display name ----
        display_user = f"meta{uuid.uuid4().hex[:4]}"
        api(admin_port, "/users", "POST", {"username": display_user, "password": "Meta@12345"})
        api(admin_port, f"/accounts/{display_user}/display-name", "PUT", {"display_name": "张三（测试）"})
        directory = {item["username"]: item for item in api(admin_port, "/accounts/directory").get("items", [])}
        check("账户显示名写入控制台数据库", directory.get(display_user, {}).get("display_name") == "张三（测试）")
        api(admin_port, f"/users/{display_user}", "DELETE")
        purge_archived(admin_port, display_user)

        # ------------------------------------------------- request workflow --
        req_repo = f"reqe2e{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": req_repo, "template": "empty"})
        created_req = api(viewer_port, "/requests", "POST",
                          {"repo": req_repo, "path": "/", "access": "r", "days": 1, "reason": "e2e"})
        check("权限申请可提交", created_req.get("ok") is True and bool(created_req.get("items")),
              (created_req.get("items") or [{}])[0].get("state"))
        req_id = (created_req.get("items") or [{}])[0].get("id")
        if req_id:
            api(admin_port, f"/requests/{req_id}/approve", "POST", {"note": "e2e"})
            sections = api(admin_port, f"/repos/{req_repo}/access").get("sections", {})
            check("审批通过写入权限", (sections.get("/") or {}).get(VIEWER_USER) == "r", VIEWER_USER)
            profile = api(viewer_port, "/me/profile")
            expiring = [row for row in profile.get("expiring") or [] if row.get("id") == req_id]
            check("即将到期权限可见", bool(expiring) and float(expiring[0].get("days_left") or 99) <= 2,
                  str(expiring[:1]))
            api(admin_port, "/maintenance/remind-expiring", "POST", {})
            notices = api(viewer_port, "/me/notices").get("items", [])
            check("到期前提醒已发送", any(n.get("kind") == "request-expiring"
                  and req_repo in str(n.get("title") or "") for n in notices),
                  f"{len(notices)} notices")
            renew_request = api(viewer_port, f"/requests/{req_id}/renew", "POST", {"days": 30})
            check("申请人续期生成待审批单", renew_request.get("mode") == "request"
                  and bool(renew_request.get("request_id")), str(renew_request.get("mode")))
            renew_direct = api(admin_port, f"/requests/{req_id}/renew", "POST",
                               {"days": 30, "direct": True})
            check("管理员可直接续期", renew_direct.get("mode") == "direct"
                  and bool(renew_direct.get("expires_at")), str(renew_direct.get("expires_at")))

        # self-approval must be refused: a throwaway admin requests, then decides
        self_admin = f"selfadv{uuid.uuid4().hex[:4]}"
        api(admin_port, "/users", "POST", {"username": self_admin, "password": "Self@12345"})
        api(admin_port, "/admins", "POST",
            {"username": self_admin, "role": "admin", "groups": []})
        self_port = start_proxy(self_admin, "Self@12345")
        time.sleep(1)
        own = api(self_port, "/requests", "POST",
                  {"repo": req_repo, "path": "/", "access": "r", "days": 1, "reason": "self"})
        own_id = (own.get("items") or [{}])[0].get("id")
        self_approve = api(self_port, f"/requests/{own_id}/approve", "POST", {})
        check("不能审批自己的申请", not self_approve.get("ok") and "自己" in str(self_approve.get("error", "")),
              str(self_approve.get("error") or ""))
        api(admin_port, f"/admins/{self_admin}", "DELETE")
        api(admin_port, f"/users/{self_admin}", "DELETE")

        # a short-lived grant must be recycled by the expiry worker
        expire_repo = f"reqexp{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": expire_repo, "template": "empty"})
        short = api(viewer_port, "/requests", "POST",
                    {"repo": expire_repo, "path": "/", "access": "r", "days": 1, "reason": "expiry"})
        short_id = (short.get("items") or [{}])[0].get("id")
        if short_id:
            from datetime import datetime, timedelta, timezone

            soon = (datetime.now(timezone.utc) + timedelta(seconds=3)).isoformat(timespec="seconds")
            api(admin_port, f"/requests/{short_id}/approve", "POST", {"expires_at": soon})
            expired_state, waited = "", 0
            deadline = time.time() + 35
            while time.time() < deadline:
                rows = api(admin_port, "/requests?scope=review&state=all").get("items", [])
                match = next((row for row in rows if row["id"] == short_id), None)
                expired_state = (match or {}).get("state", "")
                if expired_state == "expired":
                    break
                time.sleep(1)
            after = api(admin_port, f"/repos/{expire_repo}/access").get("sections", {})
            check("到期权限自动回收", expired_state == "expired"
                  and (after.get("/") or {}).get(VIEWER_USER) is None,
                  f"{expired_state}, rule={(after.get('/') or {}).get(VIEWER_USER)}")
            api(admin_port, f"/repos/{expire_repo}", "DELETE", {"reason": "e2e cleanup"})
            for item in api(admin_port, "/recycle").get("items", []):
                if item["name"] == expire_repo:
                    api(admin_port, f"/recycle/{item['id']}", "DELETE")
        api(admin_port, f"/repos/{req_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == req_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")

        # ------------------------------------------- path explain / partial --
        perf_repo = f"parte2e{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": perf_repo, "template": "empty"})
        api(admin_port, f"/repos/{perf_repo}/access/rules", "POST",
            {"path": "/docs", "account": VIEWER_USER, "access": "r"})
        explain = api(viewer_port, f"/repos/{perf_repo}/permissions/explain").get("explain", {})
        check("路径级权限解释", explain.get("verdict") == "partial"
              and explain.get("visible_paths") == ["/docs"], explain.get("reason"))
        listed = [row for row in api(viewer_port, "/repos?size=200").get("items", []) if row["name"] == perf_repo]
        check("子目录授权的仓库可见且标记部分", bool(listed) and listed[0].get("partial") is True)

        batch = api(admin_port, "/repos/batch/access", "POST",
                    {"repos": [perf_repo], "account": "undo-e2e", "access": "r", "path": "/"})
        version = (batch.get("history") or {}).get(perf_repo)
        if version:
            api(admin_port, f"/repos/{perf_repo}/authz/restore", "POST", {"id": version})
        after = api(admin_port, f"/repos/{perf_repo}/access").get("sections", {})
        check("批量授权可撤销", version is not None and "undo-e2e" not in (after.get("/") or {}),
              f"version={version}")
        api(admin_port, f"/repos/{perf_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == perf_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")

        # ------------------------------------------ multi-group semantics ----
        sem_user = f"sem{uuid.uuid4().hex[:4]}"
        sem_pass = "Sem@12345"
        sem_g1 = f"sema{uuid.uuid4().hex[:4]}"
        sem_g2 = f"semb{uuid.uuid4().hex[:4]}"
        api(admin_port, "/users", "POST", {"username": sem_user, "password": sem_pass})
        api(admin_port, "/groups", "POST",
            {"name": sem_g1, "display_name": "多组语义 A", "members": [sem_user]})
        api(admin_port, "/groups", "POST",
            {"name": sem_g2, "display_name": "多组语义 B", "members": [sem_user]})
        sem_port = start_proxy(sem_user, sem_pass)
        time.sleep(1)
        sem_repo = f"seme2e{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": sem_repo, "template": "empty"})
        api(admin_port, f"/repos/{sem_repo}/access", "PUT",
            {"rules": f"[/]\n@{sem_g1} = r\n@{sem_g2} = rw\n"})
        sem = api(sem_port, f"/repos/{sem_repo}/permissions/explain").get("explain", {})
        check("多组匹配取最宽松", sem.get("root_access") == "readwrite", sem.get("root_access"))
        api(admin_port, f"/repos/{sem_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == sem_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")
        api(admin_port, f"/groups/{sem_g1}", "DELETE", {"force": True})
        api(admin_port, f"/groups/{sem_g2}", "DELETE", {"force": True})
        api(admin_port, f"/users/{sem_user}", "DELETE", {"reason": "e2e cleanup"})
        purge_archived(admin_port, sem_user)

        # ------------------------------------------- approval console -------
        console_repo = f"appr{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": console_repo, "template": "empty"})
        req_ids = []
        for access in ("r", "rw"):
            created = api(viewer_port, "/requests", "POST",
                          {"repo": console_repo, "path": "/", "access": access, "days": 7, "reason": "console"})
            req_ids.append((created.get("items") or [{}])[0].get("id"))
        batch = api(admin_port, "/requests/batch/approve", "POST", {"ids": req_ids, "note": "batch"})
        secs = api(admin_port, f"/repos/{console_repo}/access").get("sections", {})
        check("批量批准申请", batch.get("approved") == len(req_ids)
              and (secs.get("/") or {}).get(VIEWER_USER) in ("r", "rw"), f"{batch.get('approved')}/{len(req_ids)}")
        stats = api(admin_port, "/requests/stats")
        check("审批统计可用", stats.get("ok") is True and "overdue" in stats,
              f"pending={stats.get('pending')}")
        console_repo2 = f"appr{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": console_repo2, "template": "empty"})
        one = api(viewer_port, "/requests", "POST",
                  {"repo": console_repo2, "path": "/", "access": "r", "days": 7, "reason": "transfer"})
        one_id = (one.get("items") or [{}])[0].get("id")
        bad = api(admin_port, f"/requests/{one_id}/transfer", "POST", {"to": "zhangwei"})
        check("转交拒绝跨组管理员", not bad.get("ok") and "不负责" in str(bad.get("error", "")),
              str(bad.get("error")))
        ok_remind = api(viewer_port, f"/requests/{one_id}/remind", "POST", {})
        twice = api(viewer_port, f"/requests/{one_id}/remind", "POST", {})
        check("催办有频率限制", ok_remind.get("ok") is True and not twice.get("ok"),
              str(twice.get("error")))
        missing_request = api(viewer_port, "/requests", "POST",
                              {"repo": console_repo2, "path": "/no-such-dir", "access": "r",
                               "days": 7, "reason": "path", "allow_missing_path": True})
        missing_id = (missing_request.get("items") or [{}])[0].get("id")
        missing_approve = api(admin_port, f"/requests/{missing_id}/approve", "POST", {})
        check("路径不存在时批准被拒", not missing_approve.get("ok"),
              str(missing_approve.get("error")))
        for cleanup_repo in (console_repo, console_repo2):
            api(admin_port, f"/repos/{cleanup_repo}", "DELETE", {"reason": "e2e cleanup"})
            for item in api(admin_port, "/recycle").get("items", []):
                if item["name"] == cleanup_repo:
                    api(admin_port, f"/recycle/{item['id']}", "DELETE")

        # --------------------------------------------------- offboarding ----
        off_user = f"offe2e{uuid.uuid4().hex[:4]}"
        off_repo = f"offrepo{uuid.uuid4().hex[:4]}"
        api(admin_port, "/users", "POST", {"username": off_user, "password": "Off@12345"})
        api(admin_port, "/repos", "POST", {"name": off_repo, "template": "empty"})
        meta = api(admin_port, f"/accounts/{off_user}/meta", "PUT",
                   {"kind": "external", "expiry": "2027-01-01", "owner": VIEWER_USER})
        check("账号属性可设置", meta.get("ok") is True
              and (meta.get("meta") or {}).get("kind") == "external",
              (meta.get("meta") or {}).get("kind"))
        denied = api(viewer_port, f"/accounts/{off_user}/meta", "PUT", {"kind": "internal"})
        check("普通账号不能改他人属性", not denied.get("ok"), str(denied.get("error")))
        api(admin_port, f"/repos/{off_repo}/access/rules", "POST",
            {"path": "/", "account": off_user, "access": "rw"})
        api(admin_port, f"/repos/{off_repo}/access/rules", "POST",
            {"path": "/", "account": VIEWER_USER, "access": "r"})
        preview = api(admin_port, f"/accounts/{off_user}/offboarding")
        rule = (preview.get("rules") or [{}])[0]
        off = api(admin_port, f"/accounts/{off_user}/offboard", "POST", {
            "rules": [{"repo": rule.get("repo"), "path": rule.get("path"),
                       "access": rule.get("access"), "mode": "transfer", "to": VIEWER_USER}],
            "reason": "e2e"})
        summary = off.get("summary") or {}
        sections = api(admin_port, f"/repos/{off_repo}/access").get("sections", {})
        check("离场预览与逐条转交", (preview.get("rules") or []) and
              (sections.get("/") or {}).get(VIEWER_USER) == "rw"
              and (sections.get("/") or {}).get(off_user) is None,
              f"rules={len(preview.get('rules') or [])} handover={summary.get('handover_id')}")
        rollback = api(admin_port, f"/handovers/{summary.get('handover_id')}/rollback", "POST", {})
        sections = (api(admin_port, f"/repos/{off_repo}/access").get("sections", {}).get("/") or {})
        check("交接可回滚且不降级接管人", rollback.get("ok") is True
              and sections.get(off_user) == "rw" and sections.get(VIEWER_USER) == "r",
              f"restored={rollback.get('restored')} viewer={sections.get(VIEWER_USER)}")
        api(admin_port, f"/repos/{off_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == off_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")
        api(admin_port, f"/users/{off_user}", "DELETE", {"reason": "e2e cleanup"})
        purge_archived(admin_port, off_user)

        # ------------------------------------------------- handovers -------
        import urllib.request as _u2

        hreq = _u2.Request(f"http://127.0.0.1:{admin_port}/admin/api/handovers/export")
        hreq.add_header("Authorization", "Basic " + base64.b64encode(
            f"{ADMIN_USER}:{ADMIN_PASS}".encode()).decode())
        with _u2.urlopen(hreq, timeout=60) as hresp:
            handover_csv = hresp.read().decode("utf-8-sig", "replace")
        hlines = [line for line in handover_csv.splitlines() if line.strip()]
        check("交接记录可导出", len(hlines) >= 1 and "离场人" in hlines[0] and "接管人" in hlines[0],
              f"{len(hlines)-1} 行")

        # ------------------------------------------------- batch import -----
        import_a = f"impa{uuid.uuid4().hex[:4]}"
        import_b = f"impb{uuid.uuid4().hex[:4]}"
        imported = api(admin_port, "/users/import", "POST", {"csv":
            f"{import_a},Pass@12345,导入甲,internal,2027-02-01,{VIEWER_USER}\n"
            f"{import_b},Pass@12345,导入乙,external,2026-12-31,zhangwei"})
        users_now = api(admin_port, "/users").get("items", [])
        check("CSV 批量建号", imported.get("ok") is True
              and set(imported.get("created") or []) == {import_a, import_b}
              and import_a in users_now and import_b in users_now,
              f"created={len(imported.get('created') or [])}")
        variant = api(admin_port, "/users/import", "POST", {"csv": "SVNADMIN,Pass@12345,大小写变体"})
        check("导入拒绝大小写变体账号", not (variant.get("created") or [])
              and bool(variant.get("failed")), str((variant.get("failed") or [{}])[0].get("error")))
        for name in (import_a, import_b):
            api(admin_port, f"/users/{name}", "DELETE", {"reason": "e2e cleanup"})
            purge_archived(admin_port, name)

        # ------------------------------------ identity scope (security) -----
        id_admin = f"idadmin{uuid.uuid4().hex[:4]}"
        id_user = f"idsub{uuid.uuid4().hex[:4]}"
        id_repo = f"idrepo{uuid.uuid4().hex[:4]}"
        api(admin_port, "/users", "POST", {"username": id_admin, "password": "Id@12345"})
        api(admin_port, "/admins", "POST", {"username": id_admin, "role": "admin", "groups": ["group1-hard"]})
        api(admin_port, "/repos", "POST", {"name": id_repo, "template": "empty"})
        api(admin_port, f"/repos/{id_repo}/access/rules", "POST",
            {"path": "/", "account": "@group1-hard", "access": "rw"})
        api(admin_port, "/users", "POST", {"username": id_user, "password": "Old@12345"})
        api(admin_port, f"/repos/{id_repo}/access/rules", "POST",
            {"path": "/", "account": id_user, "access": "r"})
        id_port = start_proxy(id_admin, "Id@12345")
        time.sleep(1)
        hijack = api(id_port, "/users", "POST",
                     {"username": id_user, "password": "Hack@12345", "reset": True})
        check("直接规则不能扩大全局账号权限", not hijack.get("ok")
              and "组内" in str(hijack.get("error", "")), str(hijack.get("error")))
        meta_view = api(id_port, f"/accounts/{id_user}/meta", "PUT", {})
        check("直接规则 scope 不泄露账号属性", meta_view.get("identity_scope") is False
              and (meta_view.get("meta") or {}).get("kind") == "",
              f"scope={meta_view.get('identity_scope')}")
        owner_denied = api(id_port, f"/accounts/{id_user}/meta", "PUT", {"owner": VIEWER_USER})
        check("负责人候选受组限制", not owner_denied.get("ok"), str(owner_denied.get("error")))
        id_report = api(id_port, "/reports/assets").get("report") or {}
        id_groups = [row.get("group") for row in id_report.get("groups") or []]
        check("资产报表按 scope 过滤", id_groups == ["group1-hard"], str(id_groups))
        api(admin_port, f"/admins/{id_admin}", "DELETE")
        api(admin_port, f"/users/{id_admin}", "DELETE")
        purge_archived(admin_port, id_admin)
        api(admin_port, f"/users/{id_user}", "DELETE")
        purge_archived(admin_port, id_user)
        api(admin_port, f"/repos/{id_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == id_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")

        # ------------------------------------------------- repo state -------
        state_repo = f"state{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": state_repo, "template": "empty"})
        api(admin_port, f"/repos/{state_repo}/access/rules", "POST",
            {"path": "/", "account": VIEWER_USER, "access": "rw"})
        api(admin_port, f"/repos/{state_repo}/state", "POST",
            {"state": "frozen", "reason": "e2e"})
        frozen_sections = (api(admin_port, f"/repos/{state_repo}/access").get("sections", {}).get("/") or {})
        frozen_detail = api(admin_port, f"/repos/{state_repo}").get("repo", {})
        check("仓库冻结收回写权限", frozen_sections.get(VIEWER_USER) == "r"
              and frozen_detail.get("readonly") is True, frozen_sections.get(VIEWER_USER))
        blocked = api(viewer_port, f"/repos/{state_repo}/access/rules", "POST",
                      {"path": "/", "account": VIEWER_USER, "access": "rw"})
        check("冻结期间不能改权限", not blocked.get("ok"), str(blocked.get("error")))
        api(admin_port, f"/repos/{state_repo}/state", "POST", {"state": "active", "reason": "e2e"})
        thawed = (api(admin_port, f"/repos/{state_repo}/access").get("sections", {}).get("/") or {})
        check("解冻恢复写权限", thawed.get(VIEWER_USER) == "rw", thawed.get(VIEWER_USER))
        api(admin_port, f"/repos/{state_repo}/state", "POST", {"state": "archived", "reason": "e2e"})
        default_names = [row["name"] for row in api(admin_port, "/repos?size=300").get("items", [])]
        all_names = [row["name"] for row in api(admin_port, "/repos?size=300&include_archived=1").get("items", [])]
        check("归档默认隐藏且可检索", state_repo not in default_names and state_repo in all_names)
        api(admin_port, f"/repos/{state_repo}/state", "POST", {"state": "active", "reason": "cleanup"})
        api(admin_port, f"/repos/{state_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == state_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")

        # --------------------------------------------- backup policy -------
        import shutil as _shutil

        bk_repo = f"bklab{uuid.uuid4().hex[:4]}"
        bk_target = r"C:\ProgramData\VisualSVN Server\dsh\suite-bk-target"
        os.makedirs(bk_target, exist_ok=True)
        for entry in os.listdir(bk_target):
            path = os.path.join(bk_target, entry)
            if os.path.isdir(path):
                _shutil.rmtree(path, ignore_errors=True)
            else:
                os.remove(path)
        api(admin_port, "/repos", "POST", {"name": bk_repo, "template": "empty"})
        api(admin_port, f"/repos/{bk_repo}/access/rules", "POST",
            {"path": "/", "account": VIEWER_USER, "access": "rw"})
        policy = api(admin_port, "/backup-policies", "POST", {
            "name": f"suite-{bk_repo}", "schedule": "daily 02:00", "kinds": ["hotcopy"],
            "keep_count": 1, "keep_days": 0, "target_dir": bk_target,
            "scope": {"repos": [bk_repo]}, "enabled": True})
        policy_id = (policy.get("item") or {}).get("id")
        started = api(admin_port, f"/backup-policies/{policy_id}/run", "POST", {})
        done = wait_job(admin_port, (started.get("job") or {}).get("id", ""))
        backups = [item for item in api(admin_port, "/backups").get("items", [])
                   if item.get("repo") == bk_repo]
        check("备份策略按目标目录执行", done.get("status") == "ok" and backups
              and all(str(item.get("path", "")).startswith(bk_target) for item in backups),
              f"{len(backups)} backups")
        started = api(admin_port, f"/backup-policies/{policy_id}/run", "POST", {})
        wait_job(admin_port, (started.get("job") or {}).get("id", ""))
        backups = [item for item in api(admin_port, "/backups").get("items", [])
                   if item.get("repo") == bk_repo]
        check("备份保留份数生效", len(backups) == 1, f"{len(backups)} backups")
        repos_before = api(admin_port, "/repos?size=300").get("total")
        started = api(admin_port, f"/backup-policies/{policy_id}/drill", "POST", {})
        drill_job = wait_job(admin_port, (started.get("job") or {}).get("id", ""))
        drill_result = drill_job.get("result") or {}
        repos_after = api(admin_port, "/repos?size=300").get("total")
        leftovers = [item for item in api(admin_port, "/repos?size=300&include_archived=1").get("items", [])
                     if "-drill-" in item.get("name", "")]
        check("恢复演练通过且无残留", drill_result.get("ok") is True
              and repos_after == repos_before and not leftovers,
              f"rev={drill_result.get('restored_revision')} files={drill_result.get('files')} "
              f"before={repos_before} after={repos_after} leftovers={leftovers[:2]}")
        api(admin_port, f"/backup-policies/{policy_id}", "DELETE")
        for item in api(admin_port, "/backups").get("items", []):
            if item.get("repo") == bk_repo:
                api(admin_port, f"/backups/{item['id']}", "DELETE")
        api(admin_port, f"/repos/{bk_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == bk_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")
        _shutil.rmtree(bk_target, ignore_errors=True)

        # ------------------------------------------------- system ops ------
        system = api(admin_port, "/system")
        tasks = system.get("tasks") or []
        gates = (system.get("gates") or {}).get("items") or []
        task_names = [item.get("name", "") for item in tasks]
        check("站点探针任务已注册", any("SiteProbe" in (item.get("name") or "")
              for item in tasks) and any("SiteProbe" in (item.get("name") or "")
              and item.get("state") != "missing" for item in tasks))
        check("系统任务可见", len(tasks) >= 5
              and all(name.startswith("VisualSVN") for name in task_names)
              and any("CapacityWatch" in name for name in task_names)
              and any("SiteProbe" in name for name in task_names),
              f"{task_names}")
        check("投产门槛可读", len(gates) >= 8 and all("key" in gate and "ok" in gate for gate in gates),
              f"{len(gates)} gates")
        cleanup = api(admin_port, "/system/staging/cleanup", "POST", {"hours": 6})
        check("staging 清理接口可用", cleanup.get("ok") is True and "removed" in cleanup)
        api(admin_port, "/system/notify-test", "POST", {})
        alerts = api(admin_port, "/system").get("alerts") or []
        check("告警通道可记录", any(item.get("event_id") for item in alerts),
              f"{len(alerts)} alerts")

        # ------------------------------------------------- form login ------
        import http.cookiejar as _cookiejar

        jar = _cookiejar.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

        def login_post(password):
            payload = json.dumps({"username": ADMIN_USER, "password": password}).encode()
            req = urllib.request.Request("http://localhost/admin/api/login", data=payload, method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("X-VSVN-Console", "1")
            try:
                with opener.open(req, timeout=30) as resp:
                    return resp.status
            except urllib.error.HTTPError as exc:
                return exc.code

        check("表单登录拒绝错误密码", login_post("definitely-wrong") == 401)
        noauth_index = http_code("http://localhost/admin/")
        noauth_me = http_code("http://localhost/admin/api/me")
        check("未登录访问显示登录页", noauth_index == 200 and noauth_me == 401,
              f"index={noauth_index} me={noauth_me}")
        login_status = login_post(ADMIN_PASS)
        me_ok = False
        try:
            with opener.open("http://localhost/admin/api/me", timeout=30) as resp:
                body = json.loads(resp.read())
                me_ok = resp.status == 200 and body.get("user") == ADMIN_USER
        except Exception:
            me_ok = False
        logout_req = urllib.request.Request("http://localhost/admin/api/logout", data=b"{}", method="POST")
        logout_req.add_header("Content-Type", "application/json")
        logout_req.add_header("X-VSVN-Console", "1")
        try:
            with opener.open(logout_req, timeout=30) as resp:
                resp.read()
        except Exception:
            pass
        me_after = 0
        try:
            with opener.open("http://localhost/admin/api/me", timeout=30) as resp:
                me_after = resp.status
        except urllib.error.HTTPError as exc:
            me_after = exc.code
        except Exception:
            me_after = 0
        check("表单登录与会话生效", login_status == 200 and me_ok and me_after == 401,
              f"login={login_status} me={me_ok} after_logout={me_after}")

        # ------------------------------------------------- session security --
        import http.cookiejar as _cj2

        sess_user = f"sess{uuid.uuid4().hex[:4]}"
        sess_pass = "Sess@12345"
        sess_pass2 = "Sess@67890"
        api(admin_port, "/users", "POST", {"username": sess_user, "password": sess_pass})

        def sess_login(password):
            jar2 = _cj2.CookieJar()
            opener2 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar2))
            payload = json.dumps({"username": sess_user, "password": password}).encode()
            req2 = urllib.request.Request("http://localhost/admin/api/login", data=payload, method="POST")
            req2.add_header("Content-Type", "application/json")
            req2.add_header("X-VSVN-Console", "1")
            try:
                with opener2.open(req2, timeout=30) as resp2:
                    return resp2.status, opener2, jar2
            except urllib.error.HTTPError as exc:
                return exc.code, opener2, jar2

        def sess_me(opener2):
            try:
                with opener2.open("http://localhost/admin/api/me", timeout=30) as resp3:
                    return resp3.status
            except urllib.error.HTTPError as exc:
                return exc.code
            except Exception:
                return 0

        code1, opener_a, jar_a = sess_login(sess_pass)
        before_me = sess_me(opener_a)
        revoke_req = urllib.request.Request("http://localhost/admin/api/me/sessions/revoke",
                                            data=b"{}", method="POST")
        revoke_req.add_header("Content-Type", "application/json")
        revoke_req.add_header("X-VSVN-Console", "1")
        try:
            with opener_a.open(revoke_req, timeout=30) as resp4:
                revoke_ok = resp4.status == 200
        except Exception:
            revoke_ok = False
        after_revoke = sess_me(opener_a)
        relogin_code, opener_b, jar_b = sess_login(sess_pass)
        check("撤销全部会话生效", code1 == 200 and before_me == 200 and revoke_ok
              and after_revoke == 401 and relogin_code == 200,
              f"before={before_me} after={after_revoke} relogin={relogin_code}")
        pwd_req = urllib.request.Request("http://localhost/admin/api/me/password",
                                         data=json.dumps({"old_password": sess_pass,
                                                          "new_password": sess_pass2}).encode(),
                                         method="POST")
        pwd_req.add_header("Content-Type", "application/json")
        pwd_req.add_header("X-VSVN-Console", "1")
        try:
            with opener_b.open(pwd_req, timeout=30) as resp5:
                pwd_ok = resp5.status == 200
        except Exception:
            pwd_ok = False
        after_pwd = sess_me(opener_b)
        relogin2, _opener_c, _jar_c = sess_login(sess_pass2)
        check("改密后旧会话失效", pwd_ok and after_pwd == 401 and relogin2 == 200,
              f"pwd={pwd_ok} cookie_after={after_pwd} relogin={relogin2}")
        retention = api(admin_port, "/access-audit/retention")
        before_days = retention.get("days")
        set_ret = api(admin_port, "/access-audit/retention", "PUT", {"days": 90})
        too_low = api(admin_port, "/access-audit/retention", "PUT", {"days": 30})
        api(admin_port, "/access-audit/retention", "PUT", {"days": before_days or 180})
        check("审计保留策略可配", set_ret.get("days") == 90 and too_low.get("ok") is False,
              f"before={before_days} low={too_low.get('error')}")
        api(admin_port, "/system/notify-config", "PUT",
            {"webhook": "https://example.com/hook-test"})
        notify_cfg = api(admin_port, "/system/notify-config")
        insecure = api(admin_port, "/system/notify-config", "PUT",
                       {"webhook": "http://example.com/hook"})
        private = api(admin_port, "/system/notify-config", "PUT",
                      {"webhook": "https://127.0.0.1/hook"})
        api(admin_port, "/system/notify-config", "PUT", {"webhook": ""})
        cleared = api(admin_port, "/system/notify-config")
        check("告警通道可配置", notify_cfg.get("configured") is True
              and "example.com" in str(notify_cfg.get("host") or "")
              and notify_cfg.get("type") == "generic"
              and insecure.get("ok") is False and private.get("ok") is False
              and cleared.get("configured") is False,
              f"host={notify_cfg.get('host')} type={notify_cfg.get('type')}")
        pruned = api(admin_port, "/maintenance/prune-audit", "POST", {})
        check("审计清理可执行", pruned.get("ok") is True and isinstance(pruned.get("removed"), dict))
        chain = api(admin_port, "/audit/verify").get("chain") or {}
        check("审计哈希链可验证", chain.get("ok") is True and chain.get("total", 0) > 0,
              f"total={chain.get('total')} legacy={chain.get('legacy_before')}")
        api(admin_port, f"/users/{sess_user}", "DELETE", {"reason": "session e2e cleanup"})
        purge_archived(admin_port, sess_user)

        # ------------------------------------------------- approval SLA -----
        sla_repo = f"sla{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": sla_repo, "template": "empty"})
        sla_req = api(viewer_port, "/requests", "POST",
                      {"repo": sla_repo, "path": "/", "access": "r", "days": 1, "reason": "sla"})
        sla_id = (sla_req.get("items") or [{}])[0].get("id")
        sla = api(admin_port, "/requests/sla").get("report") or {}
        sla_pending = [row for row in sla.get("pending") or [] if row.get("id") == sla_id]
        check("权限审批时效待处理可见", bool(sla_pending)
              and (sla.get("summary") or {}).get("pending", 0) >= 1,
              f"pending={(sla.get('summary') or {}).get('pending')}")
        if sla_id:
            api(admin_port, f"/requests/{sla_id}/approve", "POST", {"note": "sla e2e"})
        sla2 = api(admin_port, "/requests/sla").get("report") or {}
        check("权限审批时效决策已统计", (sla2.get("summary") or {}).get("decided_30", 0) >= 1,
              f"decided={(sla2.get('summary') or {}).get('decided_30')}")
        sreq = urllib.request.Request(f"http://127.0.0.1:{admin_port}/admin/api/requests/sla/export")
        sreq.add_header("Authorization", "Basic " + base64.b64encode(
            f"{ADMIN_USER}:{ADMIN_PASS}".encode()).decode())
        with urllib.request.urlopen(sreq, timeout=60) as sresp:
            sla_csv = sresp.read().decode("utf-8-sig", "replace")
        check("权限审批时效可导出", "权限审批时效报表" in sla_csv and "管理员" in sla_csv)
        api(admin_port, f"/repos/{sla_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == sla_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")

        # -------------------------------------------- svn access audit -----
        import shutil as _shutil
        import tempfile as _tempfile

        audit_repo = f"audit{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": audit_repo, "template": "empty"})
        api(admin_port, f"/repos/{audit_repo}/access/rules", "POST",
            {"path": "/", "account": VIEWER_USER, "access": "r"})
        audit_export = _tempfile.mkdtemp(prefix="vsadmin-audit-")
        subprocess.run([r"C:\Program Files\VisualSVN Server\bin\svn.exe", "export",
                        f"http://localhost/svn/{audit_repo}", audit_export,
                        "--username", VIEWER_USER, "--password", VIEWER_PASS,
                        "--non-interactive", "--no-auth-cache"],
                       capture_output=True, text=True, timeout=120)
        audit_rows = []
        for _ in range(40):
            result = api(admin_port, f"/access-audit?repo={audit_repo}&size=20")
            audit_rows = result.get("items") or []
            if audit_rows:
                break
            time.sleep(1.5)
        check("SVN 访问审计入库", bool(audit_rows)
              and all(row.get("repo") == audit_repo for row in audit_rows)
              and any(VIEWER_USER.lower() == str(row.get("username", "")).lower() for row in audit_rows)
              and any(row.get("ip") for row in audit_rows)
              and any("checkout" in str(row.get("action", "")).lower()
                      or "export" in str(row.get("action", "")).lower() for row in audit_rows),
              f"{len(audit_rows)} events")
        areq2 = urllib.request.Request(
            f"http://127.0.0.1:{admin_port}/admin/api/access-audit/export?repo={audit_repo}")
        areq2.add_header("Authorization", "Basic " + base64.b64encode(
            f"{ADMIN_USER}:{ADMIN_PASS}".encode()).decode())
        with urllib.request.urlopen(areq2, timeout=60) as aresp2:
            audit_csv = aresp2.read().decode("utf-8-sig", "replace")
        check("访问审计可导出", "动作" in audit_csv.splitlines()[0] and audit_repo in audit_csv)
        trace = api(admin_port, f"/access-audit/user/{VIEWER_USER}?days=1")
        check("账号访问追溯", any(row.get("repo") == audit_repo for row in trace.get("repos") or []),
              f"{len(trace.get('repos') or [])} repos")
        _shutil.rmtree(audit_export, ignore_errors=True)
        api(admin_port, f"/repos/{audit_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == audit_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")

        # -------------------------------------------- lifecycle board ------
        from datetime import date, timedelta

        life_user = f"life{uuid.uuid4().hex[:4]}"
        life_expiry = (date.today() + timedelta(days=15)).isoformat()
        api(admin_port, "/users", "POST", {"username": life_user, "password": "Life@12345"})
        api(admin_port, f"/accounts/{life_user}/meta", "PUT",
            {"kind": "external", "expiry": life_expiry, "owner": ""})
        life = api(admin_port, "/accounts/lifecycle")
        life_row = next((row for row in life.get("items", []) if row["username"] == life_user), {})
        check("生命周期到期分桶与标记", life_row.get("bucket") == "0-30"
              and "no_owner" in (life_row.get("flags") or []),
              f"bucket={life_row.get('bucket')} flags={life_row.get('flags')}")
        renewed = api(admin_port, "/accounts/lifecycle/renew", "POST",
                      {"usernames": [life_user], "days": 60})
        expected = (date.today() + timedelta(days=60)).isoformat()
        check("批量续期生效", renewed.get("expiry") == expected,
              f"{renewed.get('expiry')}")
        lreq = urllib.request.Request(f"http://127.0.0.1:{admin_port}/admin/api/accounts/lifecycle/export")
        lreq.add_header("Authorization", "Basic " + base64.b64encode(
            f"{ADMIN_USER}:{ADMIN_PASS}".encode()).decode())
        with urllib.request.urlopen(lreq, timeout=60) as lresp:
            life_csv = lresp.read().decode("utf-8-sig", "replace")
        check("生命周期可导出", "剩余天数" in life_csv.splitlines()[0] and "分桶" in life_csv.splitlines()[0])
        api(admin_port, f"/users/{life_user}", "DELETE", {"reason": "e2e cleanup"})
        api(admin_port, f"/accounts/archived/{life_user}", "DELETE")

        # ------------------------------------------- production import -----
        imp_user = f"imp{uuid.uuid4().hex[:4]}"
        imp_group = f"impg{uuid.uuid4().hex[:4]}"
        imp_password = "Import@12345"
        digest = subprocess.run([r"C:\Program Files\VisualSVN Server\bin\openssl.exe",
                                 "passwd", "-apr1", imp_password],
                                capture_output=True, text=True).stdout.strip()
        imp_htpasswd = f"{imp_user}:{digest}\n"
        imp_groups = f"[groups]\n{imp_group} = {imp_user},{VIEWER_USER}\n"
        preview = api(admin_port, "/production-import/preview", "POST",
                      {"htpasswd": imp_htpasswd, "groups": imp_groups}).get("diff") or {}
        users_diff = preview.get("users") or {}
        groups_diff = preview.get("groups") or {}
        check("生产导入预览差异", imp_user in (users_diff.get("added") or [])
              and any(change.get("group") == imp_group
                      for change in (groups_diff.get("changes") or [])),
              f"added={users_diff.get('added')}")
        applied = api(admin_port, "/production-import/apply", "POST",
                      {"htpasswd": imp_htpasswd, "groups": imp_groups, "confirm": True})
        check("生产导入生成快照", bool(applied.get("snapshot")),
              str(applied.get("snapshot")))
        imp_port = 8891
        imp_proxy = subprocess.Popen([sys.executable, r"C:\vsadmin\tests\proxy.py",
                                      str(imp_port), imp_user, imp_password],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        logged_in = False
        try:
            for _ in range(20):
                try:
                    req = urllib.request.Request(f"http://127.0.0.1:{imp_port}/admin/api/me")
                    req.add_header("X-VSVN-Console", "1")
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        logged_in = resp.status == 200
                    break
                except Exception:
                    time.sleep(0.4)
        finally:
            imp_proxy.terminate()
        check("生产导入后 apr1 哈希可登录", logged_in)
        rolled = api(admin_port, "/production-import/rollback", "POST",
                     {"snapshot": applied.get("snapshot")})
        users_after = api(admin_port, "/users").get("items", [])
        groups_after = {group["name"] for group in api(admin_port, "/groups").get("items", [])}
        check("生产导入可回滚", rolled.get("restored") and imp_user not in users_after
              and imp_group not in groups_after,
              f"restored={rolled.get('restored')}")

        # ------------------------------------------------ group repair ------
        grp_src = f"msrc{uuid.uuid4().hex[:4]}"
        grp_dst = f"mtgt{uuid.uuid4().hex[:4]}"
        grp_repo = f"grp{uuid.uuid4().hex[:4]}"
        api(admin_port, "/groups", "POST", {"name": grp_src, "members": [VIEWER_USER]})
        api(admin_port, "/groups", "POST", {"name": grp_dst, "members": []})
        api(admin_port, "/repos", "POST", {"name": grp_repo, "template": "empty"})
        api(admin_port, f"/repos/{grp_repo}/access/rules", "POST",
            {"path": "/", "account": "@" + grp_src, "access": "rw"})
        merged = api(admin_port, "/groups/repair", "POST",
                     {"action": "merge", "source": grp_src, "target": grp_dst})
        merged_authz = (api(admin_port, f"/repos/{grp_repo}/access").get("sections", {}).get("/") or {})
        group_list = {row["name"]: row for row in api(admin_port, "/groups").get("items", [])}
        check("组合并改写授权", merged.get("ok") is True
              and merged_authz.get("@" + grp_dst) == "rw"
              and grp_src not in group_list
              and [m["username"] for m in group_list.get(grp_dst, {}).get("members", [])] == [VIEWER_USER],
              f"authz={merged_authz}")
        empty_group = f"empty{uuid.uuid4().hex[:4]}"
        api(admin_port, "/groups", "POST", {"name": empty_group, "members": []})
        dry = api(admin_port, "/groups/repair", "POST", {"action": "delete_empty", "dry_run": True})
        check("空组删除可预演", empty_group in (dry.get("would_remove") or []),
              f"{len(dry.get('would_remove') or [])} candidates")
        api(admin_port, f"/groups/{empty_group}", "DELETE", {"force": True})
        api(admin_port, f"/repos/{grp_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == grp_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")
        api(admin_port, f"/groups/{grp_src}", "DELETE", {"force": True})
        api(admin_port, f"/groups/{grp_dst}", "DELETE", {"force": True})

        # ------------------------------------------------- asset report ----
        assets = api(admin_port, "/reports/assets").get("report") or {}
        check("资产报表按组汇总", len(assets.get("groups") or []) >= 5
              and (assets.get("summary") or {}).get("repos", 0) > 0,
              f"groups={len(assets.get('groups') or [])}")
        areq = urllib.request.Request(f"http://127.0.0.1:{admin_port}/admin/api/reports/assets/export")
        areq.add_header("Authorization", "Basic " + base64.b64encode(
            f"{ADMIN_USER}:{ADMIN_PASS}".encode()).decode())
        with urllib.request.urlopen(areq, timeout=60) as aresp:
            asset_csv = aresp.read().decode("utf-8-sig", "replace")
        check("资产报表可导出", "资产与权限健康报表" in asset_csv and "僵尸库" in asset_csv)

        # ------------------------------------------------------- groups -----
        group_name = f"e2e-group-{suffix}"
        created_group = api(admin_port, "/groups", "POST",
                            {"name": group_name, "display_name": "测试分组", "members": [ADMIN_USER]})
        groups_list = {item["name"]: item for item in api(admin_port, "/groups").get("items", [])}
        check("创建分组并写入 VisualSVN", created_group.get("ok") is True and group_name in groups_list,
              group_name)
        check("分组显示名保存在控制台数据库",
              groups_list.get(group_name, {}).get("display_name") == "测试分组")
        check("分组成员可读", groups_list.get(group_name, {}).get("count") == 1)
        api(admin_port, f"/groups/{group_name}/access", "POST", {"repos": [repo], "access": "r"})
        matrix = {item["repo"]: item["access"]
                  for item in api(admin_port, f"/groups/{group_name}/repos").get("items", [])}
        check("分组权限矩阵可读", matrix.get(repo) == "read", matrix.get(repo))
        api(admin_port, f"/groups/{group_name}", "DELETE", {"force": True})
        check("删除分组", group_name not in {item["name"] for item in api(admin_port, "/groups").get("items", [])})

        # ------------------------------------------ scoped administrator ----
        scoped_user = f"scoped{uuid.uuid4().hex[:4]}"
        scoped_pass = "Scoped@12345"
        api(admin_port, "/users", "POST", {"username": scoped_user, "password": scoped_pass})
        api(admin_port, "/admins", "POST",
            {"username": scoped_user, "role": "admin", "groups": ["group1-hard"]})
        scoped_port = start_proxy(scoped_user, scoped_pass)
        time.sleep(1)
        scoped_me = api(scoped_port, "/me")
        check("组管理员登录并带组信息",
              scoped_me.get("role") == "admin" and "group1-hard" in (scoped_me.get("groups") or []),
              str(scoped_me.get("groups")))
        check("组管理员看不到管理员列表",
              http_code(f"http://127.0.0.1:{scoped_port}/admin/api/admins") == 403)
        check("组管理员不能分配角色",
              not api(scoped_port, "/admins", "POST",
                      {"username": scoped_user, "role": "superadmin"}).get("ok"))
        check("组管理员不能给账号分配角色",
              not api(scoped_port, "/users", "POST",
                      {"username": scoped_user, "password": scoped_pass, "role": "admin"}).get("ok"))
        all_total = api(admin_port, "/repos?size=200").get("total", 0)
        scoped_total = api(scoped_port, "/repos?size=200").get("total", 0)
        check("组管理员仓库范围受限", 0 < scoped_total < all_total, f"{scoped_total}/{all_total}")
        api(admin_port, f"/admins/{scoped_user}", "DELETE")
        api(admin_port, f"/users/{scoped_user}", "DELETE")
        purge_archived(admin_port, scoped_user)

        # ------------------------------------------------ repo transfer ------
        tr_repo = f"tr{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": tr_repo, "template": "empty"})
        api(admin_port, f"/repos/{tr_repo}/access/rules", "POST",
            {"path": "/", "account": "@engineer", "access": "rw"})
        dry = api(admin_port, f"/repos/{tr_repo}/transfer", "POST",
                  {"from_group": "engineer", "to_group": "group1-hard", "dry_run": True})
        before = (api(admin_port, f"/repos/{tr_repo}/access").get("sections", {}).get("/") or {})
        check("跨组移交可预演", dry.get("dry_run") is True and bool(dry.get("changes"))
              and "@engineer" in before, str(dry.get("changes"))[:60])
        moved = api(admin_port, f"/repos/{tr_repo}/transfer", "POST",
                    {"from_group": "engineer", "to_group": "group1-hard"})
        after = (api(admin_port, f"/repos/{tr_repo}/access").get("sections", {}).get("/") or {})
        check("跨组移交换写授权", moved.get("ok") is True
              and after.get("@group1-hard") == "rw" and "@engineer" not in after,
              str(after))
        bad = api(admin_port, f"/repos/{tr_repo}/transfer", "POST",
                  {"from_group": "group1-hard", "to_group": "no-such-group"})
        check("移交目标组必须存在", bad.get("ok") is False, str(bad.get("error"))[:60])
        api(admin_port, f"/repos/{tr_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == tr_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")

        # -------------------------------------------------- high-risk review --
        hr_approver = f"hrappr{uuid.uuid4().hex[:4]}"
        hr_approver_pass = "Appr@12345"
        api(admin_port, "/users", "POST", {"username": hr_approver, "password": hr_approver_pass})
        api(admin_port, "/admins", "POST", {"username": hr_approver, "role": "superadmin"})
        hr_port = start_proxy(hr_approver, hr_approver_pass)
        time.sleep(1)
        hr_repo = f"hr{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": hr_repo, "template": "empty"})
        api(admin_port, "/highrisk/config", "PUT", {"enforced": ["purge", "dump", "hook", "restore"]})

        def hr_pending(kind, repo_name):
            rows = api(admin_port, "/highrisk?state=pending").get("items") or []
            return next((row for row in rows
                         if row.get("kind") == kind and row.get("repo") == repo_name), None)

        # -------------------------------------------------- login security ---
        weak_user = f"weak{uuid.uuid4().hex[:4]}"
        api(admin_port, "/users", "POST", {"username": weak_user, "password": "password123"})
        overview = api(admin_port, "/security/overview")
        weak_names = [item.get("username", "").lower() for item in (overview.get("weak_users") or [])]
        check("弱口令可识别", weak_user.lower() in weak_names,
              f"weak={overview.get('weak_count')}")
        blocked_ok = api(admin_port, f"/users/{weak_user}/block", "POST", {"reason": "e2e"})
        login_blocked = None
        try:
            req = urllib.request.Request(f"http://localhost/admin/api/login",
                data=json.dumps({"username": weak_user, "password": "password123"}).encode(), method="POST")
            req.add_header("Content-Type", "application/json")
            req.add_header("X-VSVN-Console", "1")
            urllib.request.urlopen(req, timeout=30)
            login_blocked = 200
        except urllib.error.HTTPError as exc:
            login_blocked = exc.code
        except Exception:
            login_blocked = 0
        api(admin_port, f"/users/{weak_user}/unblock", "POST", {})
        check("临时封禁生效", blocked_ok.get("ok") is True and login_blocked == 403, f"login={login_blocked}")
        for _ in range(6):
            try:
                req = urllib.request.Request("http://localhost/admin/api/login",
                    data=json.dumps({"username": weak_user, "password": "wrong-pass"}).encode(), method="POST")
                req.add_header("Content-Type", "application/json")
                req.add_header("X-VSVN-Console", "1")
                urllib.request.urlopen(req, timeout=20)
            except Exception:
                pass
        scan = api(admin_port, "/security/scan-login-failures", "POST", {})
        check("登录失败可扫描聚合", scan.get("ok") is True and isinstance(scan.get("findings"), list),
              f"findings={len(scan.get('findings') or [])}")
        # successful login records last_login visible in directory
        import http.cookiejar as _http_cj
        jar2 = _http_cj.CookieJar()
        opener2 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar2))
        login_req = urllib.request.Request("http://localhost/admin/api/login",
            data=json.dumps({"username": weak_user, "password": "password123"}).encode(), method="POST")
        login_req.add_header("Content-Type", "application/json")
        login_req.add_header("X-VSVN-Console", "1")
        try:
            opener2.open(login_req, timeout=30).read()
        except Exception:
            pass
        directory = api(admin_port, "/accounts/directory").get("items") or []
        row = next((item for item in directory if item.get("username") == ADMIN_USER), {})
        check("最近登录可追踪", bool((row.get("last_login") or {}).get("at")),
              str(row.get("last_login")))
        reset_user = f"reset{uuid.uuid4().hex[:4]}"
        api(admin_port, "/users", "POST", {"username": reset_user, "password": "Old@12345"})
        reset_done = api(admin_port, "/users", "POST",
                         {"username": reset_user, "password": "New@67890", "reset": True})
        def _basic_me(password):
            req = urllib.request.Request("http://localhost/admin/api/me")
            req.add_header("Authorization", "Basic " + base64.b64encode(
                f"{reset_user}:{password}".encode()).decode())
            try:
                urllib.request.urlopen(req, timeout=30)
                return 200
            except urllib.error.HTTPError as exc:
                return exc.code
            except Exception:
                return 0
        old_login = _basic_me("Old@12345")
        new_login = _basic_me("New@67890")
        api(admin_port, f"/users/{reset_user}", "DELETE", {"reason": "reset e2e cleanup"})
        purge_archived(admin_port, reset_user)
        check("管理员重置密码生效", reset_done.get("reset") is True
              and old_login == 401 and new_login == 200,
              f"basic old={old_login} new={new_login}")
        api(admin_port, f"/users/{weak_user}", "DELETE", {"reason": "e2e cleanup"})
        purge_archived(admin_port, weak_user)

        # ------------------------------------------ sensitive repo grants ---
        api(admin_port, f"/repos/{hr_repo}/sensitivity", "PUT",
            {"level": "sensitive", "reason": "e2e sensitive"})
        grant_blocked = api(admin_port, f"/repos/{hr_repo}/access/rules", "POST",
                            {"path": "/", "account": VIEWER_USER, "access": "rw"})
        grant_req = hr_pending("grant", hr_repo)
        sections_before = api(admin_port, f"/repos/{hr_repo}/access").get("sections") or {}
        check("敏感仓库授权需复核", grant_blocked.get("ok") is False and bool(grant_req)
              and VIEWER_USER not in (sections_before.get("/") or {}),
              str(grant_blocked.get("error"))[:50])
        grant_approved = api(hr_port, f"/highrisk/{grant_req['id']}/approve", "POST",
                             {"note": "e2e grant"}) if grant_req else {}
        sections_after = api(admin_port, f"/repos/{hr_repo}/access").get("sections") or {}
        check("复核通过后授权生效", grant_approved.get("ok") is True
              and (sections_after.get("/") or {}).get(VIEWER_USER) == "rw",
              str(grant_approved.get("error"))[:50])
        api(admin_port, f"/repos/{hr_repo}/access/rules", "DELETE",
            {"path": "/", "account": VIEWER_USER})
        api(admin_port, f"/repos/{hr_repo}/sensitivity", "PUT",
            {"level": "normal", "reason": ""})
        normal_grant = api(admin_port, f"/repos/{hr_repo}/access/rules", "POST",
                           {"path": "/", "account": VIEWER_USER, "access": "rw"})
        check("普通仓库授权无需复核", normal_grant.get("ok") is True,
              str(normal_grant.get("error"))[:40])
        api(admin_port, f"/repos/{hr_repo}/access/rules", "DELETE",
            {"path": "/", "account": VIEWER_USER})

        # -------------------------------------------------- access review --
        api(admin_port, f"/repos/{hr_repo}/access/rules", "POST",
            {"path": "/", "account": VIEWER_USER, "access": "rw"})
        api(admin_port, f"/repos/{hr_repo}/access/rules", "POST",
            {"path": "/", "account": ADMIN_USER, "access": "rw"})
        review = api(admin_port, f"/access-review?repo={hr_repo}")
        review_rows = review.get("items") or []
        viewer_row = next((row for row in review_rows if row["account"] == VIEWER_USER), {})
        kept = api(admin_port, "/access-review/decision", "POST",
                   {"repo": hr_repo, "path": "/", "account": VIEWER_USER,
                    "decision": "keep", "note": "季度复核保持"})
        after_keep = api(admin_port, f"/access-review?repo={hr_repo}")
        kept_row = next((row for row in (after_keep.get("items") or [])
                         if row["account"] == VIEWER_USER), {})
        paged = api(admin_port, "/access-review?size=1&page=2")
        check("权限复核可分页", paged.get("size") == 1 and paged.get("pages", 0) >= 1
              and len(paged.get("items") or []) <= 1 and paged.get("total", 0) >= 1,
              f"total={paged.get('total')} pages={paged.get('pages')}")
        check("权限复核可保持", bool(viewer_row) and kept.get("ok") is True
              and kept_row.get("decision") == "keep", str(kept_row.get("decision")))
        api(admin_port, "/access-review/decision", "POST",
            {"repo": hr_repo, "path": "/", "account": VIEWER_USER,
             "decision": "readonly", "note": "降只读"})
        sections = api(admin_port, f"/repos/{hr_repo}/access").get("sections") or {}
        readonly_ok = (sections.get("/") or {}).get(VIEWER_USER) == "r"
        revoked = api(admin_port, "/access-review/decision", "POST",
                      {"repo": hr_repo, "path": "/", "account": VIEWER_USER,
                       "decision": "revoke", "note": "复核撤销"})
        sections = api(admin_port, f"/repos/{hr_repo}/access").get("sections") or {}
        check("权限复核可降只读并撤销", readonly_ok and revoked.get("ok") is True
              and VIEWER_USER not in (sections.get("/") or {}), str(revoked.get("error"))[:40])
        self_review_rule = api(admin_port, "/access-review/decision", "POST",
                               {"repo": hr_repo, "path": "/", "account": ADMIN_USER,
                                "decision": "revoke", "note": "自证"})
        api(admin_port, f"/repos/{hr_repo}/access/rules", "DELETE",
            {"path": "/", "account": ADMIN_USER})
        check("禁止复核自己的授权", self_review_rule.get("ok") is False,
              str(self_review_rule.get("error"))[:40])
        import urllib.error as _urlerr
        export_req = urllib.request.Request(
            f"http://127.0.0.1:{admin_port}/admin/api/access-review/export?days=90&repo={hr_repo}")
        export_req.add_header("Authorization", "Basic " + base64.b64encode(
            f"{ADMIN_USER}:{ADMIN_PASS}".encode()).decode())
        export_text = ""
        try:
            with urllib.request.urlopen(export_req, timeout=60) as resp:
                export_text = resp.read().decode("utf-8")
        except Exception:
            export_text = ""
        check("权限复核报告可导出", "repo,path,account" in export_text,
              f"{len(export_text)} bytes")

        blocked = api(admin_port, f"/repos/{hr_repo}/hooks/pre-commit", "PUT",
                      {"content": "echo reviewed", "enabled": True})
        hook_req = hr_pending("hook", hr_repo)
        check("高危操作被拦截", blocked.get("ok") is False and bool(hook_req),
              str(blocked.get("error"))[:60])
        self_review = api(admin_port, f"/highrisk/{hook_req['id']}/approve", "POST", {}) if hook_req else {}
        check("不能自批高危操作", self_review.get("ok") is False, str(self_review.get("error"))[:40])
        approved = api(hr_port, f"/highrisk/{hook_req['id']}/approve", "POST",
                       {"note": "e2e"}) if hook_req else {}
        hook_now = api(admin_port, f"/repos/{hr_repo}/hooks/pre-commit").get("hook") or {}
        check("另一超管通过后执行钩子", approved.get("ok") is True
              and "echo reviewed" in str(hook_now.get("content") or ""),
              str(approved.get("result"))[:60])

        dump_blocked = api(admin_port, f"/repos/{hr_repo}/dump")
        dump_req = hr_pending("dump", hr_repo)
        dump_approved = api(hr_port, f"/highrisk/{dump_req['id']}/approve", "POST", {}) if dump_req else {}
        dump_token = ((dump_approved.get("result") or {}).get("download_token"))
        dump_bytes = 0
        second_status = 0
        if dump_token:
            download_req = urllib.request.Request(
                f"http://127.0.0.1:{admin_port}/admin/api/highrisk/download/{dump_token}")
            download_req.add_header("X-VSVN-Console", "1")
            try:
                with urllib.request.urlopen(download_req, timeout=60) as resp:
                    dump_bytes = len(resp.read())
            except Exception:
                dump_bytes = 0
            second_status = http_code(
                f"http://127.0.0.1:{admin_port}/admin/api/highrisk/download/{dump_token}")
        check("导出需复核且链接一次性", dump_blocked.get("ok") is False and dump_bytes > 0
              and second_status in (410, 404),
              f"bytes={dump_bytes} second={second_status}")

        hr_purge_repo = f"hrp{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": hr_purge_repo, "template": "empty"})
        api(admin_port, f"/repos/{hr_purge_repo}", "DELETE", {"reason": "highrisk e2e"})
        recycled = [item for item in api(admin_port, "/recycle").get("items", [])
                    if item["name"] == hr_purge_repo]
        purge_ok = False
        if recycled:
            rid = recycled[0]["id"]
            purge_blocked = api(admin_port, f"/recycle/{rid}", "DELETE")
            purge_req = next((row for row in (api(admin_port, "/highrisk?state=pending").get("items") or [])
                              if row.get("kind") == "purge" and row.get("target") == rid), None)
            purge_approved = api(hr_port, f"/highrisk/{purge_req['id']}/approve", "POST", {}) if purge_req else {}
            remaining = api(admin_port, "/recycle").get("items", [])
            purge_ok = (purge_blocked.get("ok") is False and purge_approved.get("ok") is True
                        and all(item["id"] != rid for item in remaining))
        check("彻底删除需复核", purge_ok)

        api(admin_port, f"/repos/{hr_repo}/hooks/pre-commit", "PUT",
            {"content": "echo rejected", "enabled": True})
        reject_req = hr_pending("hook", hr_repo)
        rejected = api(hr_port, f"/highrisk/{reject_req['id']}/reject", "POST",
                       {"note": "e2e reject"}) if reject_req else {}
        hook_after_reject = api(admin_port, f"/repos/{hr_repo}/hooks/pre-commit").get("hook") or {}
        api(admin_port, f"/repos/{hr_repo}/hooks/pre-commit", "PUT",
            {"content": "echo cancel", "enabled": True})
        cancel_req = hr_pending("hook", hr_repo)
        cancelled = api(admin_port, f"/highrisk/{cancel_req['id']}/cancel", "POST", {}) if cancel_req else {}
        hook_cancelled = api(admin_port, f"/repos/{hr_repo}/hooks/pre-commit").get("hook") or {}
        check("高危复核可取消", cancelled.get("ok") is True
              and "echo cancel" not in str(hook_cancelled.get("content") or ""),
              str(cancelled.get("error"))[:40])
        check("拒绝复核不执行", rejected.get("ok") is True
              and "echo rejected" not in str(hook_after_reject.get("content") or ""))

        # backup integrity check (L1 all selected + L2 latest hotcopy)
        integrity_started = api(admin_port, "/backups/integrity-check", "POST", {"scope": "latest"})
        integrity_job = wait_job(admin_port, (integrity_started.get("job") or {}).get("id", ""), timeout=300)
        integrity_result = integrity_job.get("result") or {}
        integrity_meta = api(admin_port, "/backups/integrity").get("integrity") or {}
        check("备份完整性校验", integrity_result.get("checked", 0) > 0
              and integrity_result.get("latest_failed", 0) == 0
              and integrity_meta.get("last_run"),
              f"checked={integrity_result.get('checked')} failed={len(integrity_result.get('failed') or [])}")

        # restore backup: double approval + stale authz filtering
        rsa_user = f"rsau{uuid.uuid4().hex[:4]}"
        api(admin_port, "/users", "POST", {"username": rsa_user, "password": "Rsa@12345"})
        rsa_repo = f"rsa{uuid.uuid4().hex[:4]}"
        api(admin_port, "/repos", "POST", {"name": rsa_repo, "template": "empty"})
        api(admin_port, f"/repos/{rsa_repo}/access/rules", "POST",
            {"path": "/", "account": "@engineer", "access": "rw"})
        api(admin_port, f"/repos/{rsa_repo}/access/rules", "POST",
            {"path": "/", "account": rsa_user, "access": "rw"})
        backup_started = api(admin_port, "/backups", "POST",
                             {"repo": rsa_repo, "kind": "hotcopy"})
        backup_job = wait_job(admin_port, (backup_started.get("job") or {}).get("id", ""))
        bid = (backup_job.get("result") or {}).get("id", "")
        api(admin_port, f"/users/{rsa_user}", "DELETE", {"reason": "stale user"})
        purge_archived(admin_port, rsa_user)
        rsa_restored = f"rsar{uuid.uuid4().hex[:4]}"
        restore_blocked = api(admin_port, f"/backups/{bid}/restore", "POST",
                             {"name": rsa_restored})
        restore_req = next((row for row in (api(admin_port, "/highrisk?state=pending").get("items") or [])
                            if row.get("kind") == "restore" and row.get("target") == bid), None)
        restore_approved = api(hr_port, f"/highrisk/{restore_req['id']}/approve", "POST", {}) if restore_req else {}
        check("恢复备份需双人复核", restore_blocked.get("ok") is False
              and restore_approved.get("ok") is True, str(restore_approved.get("result"))[:60])
        restored_detail = api(admin_port, f"/repos/{rsa_restored}").get("repo") or {}
        restored_sections = (api(admin_port, f"/repos/{rsa_restored}/access").get("sections", {}).get("/") or {})
        report = restored_detail.get("restore_report") or {}
        filtered_accounts = [item.get("account") for item in report.get("removed") or []]
        check("恢复后过滤失效账号授权", (report.get("filtered") or 0) >= 1
              and rsa_user not in restored_sections
              and rsa_user in [str(item).lower() for item in filtered_accounts],
              f"filtered={report.get('filtered')} report={filtered_accounts[:3]}")
        api(admin_port, "/highrisk/config", "PUT", {"enforced": []})
        api(admin_port, f"/repos/{rsa_restored}", "DELETE", {"reason": "e2e cleanup"})
        api(admin_port, f"/repos/{rsa_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] in (rsa_repo, rsa_restored):
                api(admin_port, f"/recycle/{item['id']}", "DELETE")
        if bid:
            api(admin_port, f"/backups/{bid}", "DELETE")
        purge_archived(admin_port, rsa_user)
        api(admin_port, "/highrisk/config", "PUT", {"enforced": ["purge", "dump", "hook", "restore"]})

        api(admin_port, "/highrisk/config", "PUT", {"enforced": []})
        api(admin_port, f"/repos/{hr_repo}", "DELETE", {"reason": "e2e cleanup"})
        for item in api(admin_port, "/recycle").get("items", []):
            if item["name"] == hr_repo:
                api(admin_port, f"/recycle/{item['id']}", "DELETE")
        api(admin_port, f"/admins/{hr_approver}", "DELETE")
        api(admin_port, f"/users/{hr_approver}", "DELETE")
        purge_archived(admin_port, hr_approver)

    # ------------------------------------------------------------- cleanup ----
    api(admin_port, f"/repos/{repo}", "DELETE", {"reason": "验证清理"})
    for item in api(admin_port, "/recycle").get("items", []):
        if item["name"].startswith("verify-"):
            api(admin_port, f"/recycle/{item['id']}", "DELETE")

    passed = sum(1 for r in RESULTS if r["ok"])
    total = len(RESULTS)
    purge_test_archives(admin_port)
    # restore the production default after tests that disable forced review
    api(admin_port, "/highrisk/config", "PUT", {"enforced": ["purge", "dump", "hook", "restore"]})
    print(f"\n== {passed}/{total} 通过 ==")
    with open(os.path.join(SHOTS, "verify-report.json"), "w", encoding="utf-8") as fh:
        json.dump(RESULTS, fh, ensure_ascii=False, indent=2)
    print("report:", os.path.join(SHOTS, "verify-report.json"))
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
