"""NativeShell acceptance smoke test.

Serves the *source* SPA exactly the way deploy/install.ps1 wires it under
http://<server>/!/:

  /!/            -> webui/admin/index.html with /admin/static rewritten to
                    /!/static, the inline config script replaced by config.js
  /!/static/*    -> webui/admin/static/*
  /!/api/*       -> reverse proxy to the console through Apache (real Basic)

so the checks run against the code in this working tree, without touching the
installed WebUI. Edge is driven through CDP; HTTP Basic is simulated with the
same realm as VisualSVN so switch-account/logout can be verified end to end.

Run:  python tests\\nativeshell_smoke.py
Exit: 0 = all checks passed, 1 = at least one failure.
Report: docs\\walk\\nativeshell-smoke.json
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import websocket

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "webui" / "admin" / "static"
INDEX = ROOT / "webui" / "admin" / "index.html"
REPORT = ROOT / "docs" / "walk" / "nativeshell-smoke.json"

# Git-Bash/GBK consoles cannot encode U+FFFD (garbled paths from an older
# backend); never let logging kill a test run.
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
HOST = "127.0.0.1"
PORT = int(os.environ.get("VSVSN_SMOKE_PORT", "8123"))
_upstream = os.environ.get("VSVSN_SMOKE_UPSTREAM", "127.0.0.1:80")
_host, _, _port = _upstream.partition(":")
UPSTREAM = (_host or "127.0.0.1", int(_port or "80"))
SMOKE_IDENTITY = os.environ.get("VSVSN_SMOKE_IDENTITY", "").strip()
USER = os.environ.get("VSVSN_TEST_ADMIN_USER", "admin")
PASS = os.environ.get("VSVSN_TEST_ADMIN_PASS", "CHANGE_ME")
REALM = "VisualSVN Server"

CONFIG_JS = (
    'window.__VSVSN_API_ROOT__="/!/api";'
    'window.__VSVSN_ASSET_BASE__="/!/static";'
    'window.__VSVSN_HASH_MODE__=true;'
)

MIME = {
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
}


def build_index() -> bytes:
    text = INDEX.read_text(encoding="utf-8")
    text = text.replace("/admin/static", "/!/static")
    text = re.sub(r"(?s)<script>window\.__VSVSN_.*?</script>\s*", "", text)
    text = text.replace(
        '<script src="/!/static/app.js" defer></script>',
        '<script src="/!/static/config.js"></script>\r\n  '
        '<script src="/!/static/app.js" defer></script>',
    )
    return text.encode("utf-8")


class SmokeServer(ThreadingHTTPServer):
    creds = (USER, PASS)

    def handle_error(self, request, client_address):
        # The headless browser aborts keep-alive sockets on navigation; those
        # resets are expected and must not spam the test output.
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):  # silence per-request logging
        pass

    # ---------------------------------------------------------------- helpers
    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Basic "):
            return False
        try:
            raw = base64.b64decode(header[6:]).decode("utf-8")
        except Exception:
            return False
        expected = self.server.creds
        return raw == f"{expected[0]}:{expected[1]}"

    def _challenge(self):
        body = b"401 Unauthorized"
        self.send_response(401)
        self.send_header("WWW-Authenticate", f'Basic realm="{REALM}"')
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _send(self, code, body: bytes, ctype: str, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _proxy(self, method: str, path: str):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {"Authorization": self.headers.get("Authorization", "")}
        if SMOKE_IDENTITY:
            # 源码/模拟模式：直接连 DirectMode 控制台，用身份头代替 Apache Basic
            headers["X-Remote-User"] = SMOKE_IDENTITY
        for name in ("Content-Type", "X-VSVN-Console", "Accept", "Cookie"):
            if self.headers.get(name):
                headers[name] = self.headers.get(name)
        conn = http.client.HTTPConnection(*UPSTREAM, timeout=120)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            ctype = resp.getheader("Content-Type", "application/octet-stream")
            extra = {}
            for name in ("Content-Disposition", "X-Total-Count"):
                if resp.getheader(name):
                    extra[name] = resp.getheader(name)
            self._send(resp.status, data, ctype, extra)
        finally:
            conn.close()

    # -------------------------------------------------------------- dispatch
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def _dispatch(self, method: str):
        path = self.path.split("?", 1)[0]
        try:
            if path in ("/!/", "/!/index.html"):
                if not self._authorized():
                    return self._challenge()
                self._send(200, build_index(), "text/html; charset=utf-8")
            elif path == "/!/static/config.js":
                if not self._authorized():
                    return self._challenge()
                self._send(200, CONFIG_JS.encode(), MIME[".js"])
            elif path.startswith("/!/static/"):
                if not self._authorized():
                    return self._challenge()
                name = path[len("/!/static/"):]
                target = (STATIC / name).resolve()
                if STATIC.resolve() not in target.parents or not target.is_file():
                    return self._send(404, b"not found", "text/plain")
                self._send(200, target.read_bytes(),
                           MIME.get(target.suffix.lower(), "application/octet-stream"))
            elif path.startswith("/!/api/"):
                if not self._authorized():
                    return self._challenge()
                self._proxy(method, self.path)
            else:
                self._send(404, b"not found", "text/plain")
        except (BrokenPipeError, ConnectionResetError):
            pass


class Cdp:
    """Tiny CDP driver: continues Fetch requests, records Basic challenges,
    auto-accepts confirm() dialogs and collects console errors."""

    def __init__(self, user=USER, password=PASS, suffix=""):
        self.user = user
        self.password = password
        self.port = self._free_port()
        self.profile = os.path.join(os.environ.get("TEMP", r"C:\Windows\Temp"),
                                    f"vsadmin-smoke-{os.getpid()}{suffix}")
        self.proc = subprocess.Popen(
            [EDGE, f"--remote-debugging-port={self.port}", f"--user-data-dir={self.profile}",
             "--headless=new", "--disable-gpu", "--disable-extensions", "--no-first-run",
             "--no-default-browser-check", "--window-size=1440,1000", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        for _ in range(80):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/version", timeout=1):
                    break
            except Exception:
                time.sleep(0.25)
        targets = json.loads(urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/json", timeout=2).read())
        page = next(t for t in targets if t.get("type") == "page")
        self.ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=40)
        self.seq = 0
        self.errors: list[str] = []
        self.auth: list[dict] = []
        self.requests: list[str] = []
        self.answer_auth = False
        for method in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable"):
            self._call(method)
        self._call("Fetch.enable", {"handleAuthRequests": True,
                                    "patterns": [{"urlPattern": "*", "requestStage": "Request"}]})

    @staticmethod
    def _free_port(start=9350):
        for port in range(start, start + 60):
            with socket.socket() as sock:
                try:
                    sock.bind(("127.0.0.1", port))
                except OSError:
                    continue
                return port
        raise RuntimeError("no free debug port")

    def _call(self, method, params=None):
        self.seq += 1
        mid = self.seq
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
            self._event(msg)

    def _event(self, msg):
        method = msg.get("method")
        params = msg.get("params", {})
        if method == "Fetch.requestPaused":
            self.ws.send(json.dumps({"id": 900000 + self.seq, "method": "Fetch.continueRequest",
                                     "params": {"requestId": params["requestId"]}}))
            self.seq += 1
        elif method == "Fetch.authRequired":
            request = params.get("request", {})
            self.auth.append({"url": request.get("url", ""),
                              "source": params.get("authChallenge", {}).get("source", "")})
            response = "ProvideCredentials" if self.answer_auth else "CancelAuth"
            payload = {"requestId": params["requestId"],
                       "authChallengeResponse": {"response": response}}
            if response == "ProvideCredentials":
                payload["authChallengeResponse"]["username"] = self.user
                payload["authChallengeResponse"]["password"] = self.password
            self.ws.send(json.dumps({"id": 910000 + self.seq, "method": "Fetch.continueWithAuth",
                                     "params": payload}))
            self.seq += 1
        elif method == "Network.requestWillBeSent":
            self.requests.append(params.get("request", {}).get("url", ""))
        elif method == "Page.javascriptDialogOpening":
            self.ws.send(json.dumps({"id": 920000 + self.seq, "method": "Page.handleJavaScriptDialog",
                                     "params": {"accept": True}}))
            self.seq += 1
        elif method == "Runtime.exceptionThrown":
            detail = params.get("exceptionDetails", {})
            self.errors.append("exception: " + str(detail.get("text", "")) +
                               str(detail.get("exception", {}).get("description", "")))
        elif method == "Log.entryAdded":
            entry = params.get("entry", {})
            if entry.get("level") == "error":
                self.errors.append("log: " + str(entry.get("text", "")))
        elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            text = " ".join(str(a.get("value", a.get("description", "")))
                            for a in params.get("args", []))
            if text:
                self.errors.append("console: " + text)

    def pump(self, seconds):
        end = time.time() + seconds
        self.ws.settimeout(0.2)
        while time.time() < end:
            try:
                self._event(json.loads(self.ws.recv()))
            except Exception:
                continue
        self.ws.settimeout(40)

    def goto(self, url, settle=3.0):
        self._call("Page.navigate", {"url": url})
        self.pump(settle)

    def eval(self, expression):
        result = self._call("Runtime.evaluate", {"expression": expression,
                                                 "returnByValue": True,
                                                 "awaitPromise": True,
                                                 "userGesture": True})
        if result.get("exceptionDetails"):
            raise RuntimeError(result["exceptionDetails"].get("text", "eval failed"))
        return result.get("result", {}).get("value")

    def wait_for(self, expression, timeout=12.0):
        end = time.time() + timeout
        while time.time() < end:
            if self.eval(expression):
                return True
            self.pump(0.3)
        return False

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass
        subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)


CHECKS: list[dict] = []


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": str(detail)[:400]})
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail)[:160] + "]") if detail else ""))
    return bool(ok)


def http_get(path, timeout=30, creds=None):
    user, password = creds or (USER, PASS)
    req = urllib.request.Request(path)
    token = base64.b64encode(f"{user}:{password}".encode()).decode()
    req.add_header("Authorization", "Basic " + token)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read(), dict(resp.headers)


def api_json(method, path, payload=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request("http://127.0.0.1" + path, data=data, method=method)
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode())
    req.add_header("X-VSVN-Console", "1")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


VIEWER_USER = os.environ.get("VSVSN_TEST_VIEWER_USER", "smokeviewer")
VIEWER_PASS = os.environ.get("VSVSN_TEST_VIEWER_PASS", "Smoke#2026")
VIEWER_PORT = PORT + 1
VIEWER_IS_TEMP = not os.environ.get("VSVSN_TEST_VIEWER_USER")


def ensure_viewer():
    # Idempotent: reset=true also succeeds when the account already exists.
    status, body = api_json("POST", "/!/api/users",
                            {"username": VIEWER_USER, "password": VIEWER_PASS, "reset": True})
    if status == 200:
        return status, body
    # An earlier run deleted it: a deleted account is archived and blocks
    # recreation, so purge the archive row and try once more.
    api_json("DELETE", "/!/api/accounts/archived/" + VIEWER_USER)
    return api_json("POST", "/!/api/users",
                    {"username": VIEWER_USER, "password": VIEWER_PASS, "reset": True})


def disable_viewer():
    if not VIEWER_IS_TEMP:
        return
    # Disable instead of delete: a deleted account is archived and a later run
    # cannot recreate it without manual cleanup.
    api_json("POST", "/!/api/users/" + VIEWER_USER + "/disable", {})


def main():
    admin_server = SmokeServer((HOST, PORT), Handler)
    admin_server.creds = (USER, PASS)
    viewer_server = SmokeServer((HOST, VIEWER_PORT), Handler)
    viewer_server.creds = (VIEWER_USER, VIEWER_PASS)
    for srv in (admin_server, viewer_server):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"serving source SPA on http://{HOST}:{PORT}/!/ (admin) and :{VIEWER_PORT} (viewer) -> Apache :80")

    vstatus, vbody = ensure_viewer()
    check("测试用普通账号可用", vstatus == 200, f"status={vstatus} {vbody[:120]}")
    cdp = None
    viewer = None
    try:
        cdp = Cdp()
        cdp.answer_auth = True
        cdp.goto(f"http://{HOST}:{PORT}/!/#/info", settle=5)

        check("SPA 首屏加载（概览）", cdp.wait_for(
            "(document.querySelector('.page-title')||{}).textContent === '概览'", 15),
            cdp.eval("(document.querySelector('.page-title')||{}).textContent || document.title"))
        check("hash 模式生效", cdp.eval("window.__VSVSN_HASH_MODE__ === true") is True)
        check("API 基址为 /!/api", cdp.eval("String(window.__VSVSN_API_ROOT__)") == "/!/api")
        check("样式走 /!/static", str(cdp.eval(
            "(document.querySelector('link[rel=stylesheet]')||{}).href || ''")).endswith("/!/static/styles.css"))
        check("index 无内联配置脚本", cdp.eval(
            "document.querySelectorAll('script:not([src])').length") == 0)
        check("首屏无前端错误", not cdp.errors, "; ".join(cdp.errors[:3]))

        routes = [("repos", "仓库"), ("users", "账户"), ("system", "系统健康"),
                  ("audit", "审计日志"), ("assets", None), ("me", "个人中心")]
        for route, title in routes:
            cdp.eval(f"location.hash = '#/{route}'")
            if title:
                ok = cdp.wait_for(
                    "(document.querySelector('.page-title')||{}).textContent === " +
                    json.dumps(title, ensure_ascii=False), 8)
                actual = title if ok else cdp.eval(
                    "(document.querySelector('.page-title')||{}).textContent || ''")
            else:
                ok = cdp.wait_for("!!(document.querySelector('.page-title')||{}).textContent", 8)
                actual = cdp.eval("(document.querySelector('.page-title')||{}).textContent || ''")
                ok = ok and actual != "页面不存在"
            check(f"视图 #{route} 渲染", ok, f"title={actual}")
        check("视图切换无前端错误", not cdp.errors, "; ".join(cdp.errors[:3]))

        # Repository detail tabs: switching to history and back to overview must
        # keep the SPA on /!/#/repos/<name> (a previous bug rewrote the document
        # to /repo/<name>, cleared the hash and made the second click a no-op).
        import urllib.parse
        status, body, _ = http_get("http://127.0.0.1/!/api/repos?size=1")
        repo_item = (json.loads(body.decode("utf-8")).get("items") or [{}])[0]
        repo_name = repo_item.get("name", "")
        last_day = str(repo_item.get("last_changed") or "")[:10]
        if repo_name:
            encoded = urllib.parse.quote(repo_name, safe="")
            cdp.eval(f"location.hash = '#/repos/{encoded}'")
            opened = cdp.wait_for("!!document.querySelector('.repo-tab')", 12)
            check("仓库详情可打开", opened, repo_name)
            cdp.eval("(document.querySelector('.repo-tab[data-tab=\"history\"]')||{click:function(){}}).click()")
            hist = cdp.wait_for("location.hash.indexOf('tab=history') >= 0", 8)
            check("详情页可切到「提交历史」", hist, cdp.eval("location.hash"))

            cdp.eval("(document.querySelector('.repo-tab[data-tab=\"overview\"]')||{click:function(){}}).click()")
            back = cdp.wait_for(
                "(function(){var el=document.querySelector('.repo-tab.is-active');"
                "return !!(el && el.dataset && el.dataset.tab === 'overview');})()", 8)
            check("详情页可从「提交历史」切回「概览」", back,
                  cdp.eval("location.hash + ' active=' + ((document.querySelector('.repo-tab.is-active')||{dataset:{}}).dataset.tab || '')"))
            check("详情页切换不破坏 SPA 路径", cdp.eval("location.pathname === '/!/'"),
                  cdp.eval("location.pathname"))
            rendered = cdp.wait_for(
                "(document.getElementById('repo-tab-panel')||{innerText:''}).innerText.length > 50", 10)
            check("概览面板已重新渲染", rendered,
                  cdp.eval("(document.getElementById('repo-tab-panel')||{}).innerText.slice(0,40)"))

            # Commit diff drawer (提交审计): grouped per file, +/- coloured, and a
            # newly added file keeps its whole body (all "+" lines).
            if last_day:
                cdp.eval("location.hash = '#/commits?date=" + last_day + "&repo=" + encoded + "'")
            else:
                cdp.eval("location.hash = '#/commits'")
            cdp.wait_for("!!document.querySelector('[data-act=\"commit-diff\"]')", 15)
            diff_open = False
            # 差异抽屉要等后端把整份 diff 拉回来；大仓库/旧后端/并发负载下 5s 不够，
            # 曾出现 files=0 的假失败（同一构建手动复现均通过）。
            for index in range(6):
                cdp.eval("(function(){var bs=document.querySelectorAll('[data-act=\"commit-diff\"]');"
                         "if(bs.length<=" + str(index) + ")return false;bs[" + str(index) + "].click();"
                         "return true;})()")
                if cdp.wait_for("!!document.querySelector('.diff-file')", 15):
                    diff_open = True
                    break
                cdp.eval("(document.querySelector('[data-act=\"drawer-close\"]')||{click:function(){}}).click()")
                cdp.pump(0.4)
            file_count = cdp.eval("document.querySelectorAll('.diff-file').length")
            check("提交差异按文件分组", diff_open and file_count >= 1,
                  f"files={file_count} day={last_day}")
            ins = cdp.eval("document.querySelectorAll('.diff-file .diff-ins').length")
            dels = cdp.eval("document.querySelectorAll('.diff-file .diff-del').length")
            check("差异新增/删除着色", (ins + dels) > 0, f"ins={ins} del={dels}")
            colored = cdp.eval(
                "(function(){var el=document.querySelector('.diff-file .diff-ins');"
                "if(!el)return false;var c=getComputedStyle(el).color;"
                "var b=getComputedStyle(el.closest('.diff-block')).color;return c!==b;})()")
            check("差异行颜色已应用", colored)
            summary = cdp.eval(
                "(function(){var s=document.querySelector('.diff-file-head .diff-file-path');"
                "return s? s.textContent : '';})()")
            check("差异文件头显示路径", bool(summary), str(summary)[:80])
            cdp.eval("(document.querySelector('[data-act=\"drawer-close\"]')||{click:function(){}}).click()")
            cdp.pump(0.4)
        else:
            check("仓库详情可打开", False, "没有可用仓库")

        # The chip is the canary for hard-coded /admin/api paths: under
        # NativeShell it can only appear when its fetch goes to /!/api.
        cdp.eval("location.hash = '#/overview'")
        cdp.pump(1.0)
        has_chip = cdp.wait_for("!!document.getElementById('vs-index-chip')", 12)
        check("索引 chip 在 NativeShell 下可用（API 根修复）", has_chip,
              cdp.eval("(document.getElementById('vs-index-chip')||{}).textContent || ''"))

        status, body, headers = http_get("http://127.0.0.1/!/api/index/status")
        data = json.loads(body.decode("utf-8"))
        check("索引接口 200 且 can_refresh", status == 200 and data.get("can_refresh") is True,
              f"status={status} can_refresh={data.get('can_refresh')}")

        # Export links must stay inside the proxied API root.
        cdp.eval("location.hash = '#/assets'")
        cdp.pump(2.0)
        links = cdp.eval("Array.from(document.querySelectorAll('a[href]')).map(a=>a.getAttribute('href'))"
                         ".filter(h=>h && h.indexOf('/api/') >= 0)")
        bad = [h for h in (links or []) if not h.startswith("/!/api/")]
        check("导出链接走 /!/api", len(links or []) >= 1 and not bad, f"n={len(links or [])} bad={bad[:3]}")
        status, body, headers = http_get("http://127.0.0.1/!/api/reports/assets/export")
        check("导出接口可下载", status == 200 and len(body) > 100 and
              "attachment" in headers.get("Content-Disposition", "").lower(),
              f"status={status} bytes={len(body)}")

        # Repository check URLs must stay at the server root.
        status, body, _ = http_get("http://127.0.0.1/!/api/repos?size=1")
        item = (json.loads(body.decode("utf-8")).get("items") or [{}])[0]
        name = item.get("name", "")
        if name:
            import urllib.parse
            url = f"http://127.0.0.1/{urllib.parse.quote(name)}/"
            try:
                code = urllib.request.urlopen(
                    urllib.request.Request(url, headers={"Authorization":
                        "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode()}),
                    timeout=20).status
            except urllib.error.HTTPError as err:
                code = err.code
            check("仓库根 URL 仍为 /<repo>/", code in (200, 403), f"{name} -> {code}")
        else:
            check("仓库根 URL 仍为 /<repo>/", False, "仓库列表为空")

        # Ordinary account: no administration metrics, and the SPA must not
        # request the admin-only endpoints at all.
        viewer = Cdp(VIEWER_USER, VIEWER_PASS, suffix="-viewer")
        viewer.answer_auth = True
        viewer.goto(f"http://{HOST}:{VIEWER_PORT}/!/#/info", settle=5)
        check("普通账号概览可打开", viewer.wait_for(
            "(document.querySelector('.page-title')||{}).textContent === '概览'", 15),
            viewer.eval("(document.querySelector('.page-title')||{}).textContent || ''"))
        check("普通账号不显示统计卡（仓库/空间/账户/管理员/回收站）",
              viewer.eval("document.querySelectorAll('.stat-grid').length") == 0,
              "stat-grid count=" + str(viewer.eval("document.querySelectorAll('.stat-grid').length")))
        admin_calls = [u for u in viewer.requests
                       if "/api/stats" in u or "/api/system" in u or "size=100" in u]
        check("普通账号不请求管理员接口", not admin_calls, ",".join(admin_calls[:3]))
        check("普通账号概览无前端错误", not viewer.errors, "; ".join(viewer.errors[:3]))

        # The 提交审计 page itself is covered by tests/test_commit_scope.py
        # (its API needs the new backend installed); here we only check the nav
        # entry is no longer admin-only in the SPA.
        check("提交审计导航对普通账号可见", viewer.eval(
            "(function(){var a=document.querySelector('.nav-link[data-nav=\"commits\"]');"
            "return !!a && !a.hidden;})()"))

        check("端到端无前端错误（登出前）", not cdp.errors,
              "; ".join(cdp.errors[:3]))

        # Account switch: menu -> confirm -> POST logout -> Basic re-auth challenge.
        cdp.eval("location.hash = '#/overview'")
        cdp.pump(0.6)
        cdp.eval("document.getElementById('user-menu-btn').click()")
        cdp.pump(0.5)
        opened = cdp.eval("!!document.getElementById('user-menu-pop') && "
                          "!document.getElementById('user-menu-pop').hidden")
        check("账号菜单可展开", opened)
        before = len(cdp.auth)
        cdp.answer_auth = False
        cdp.eval("(document.querySelector('[data-act=\"switch-user\"]')||{click:function(){}})"
                 ".click()")
        cdp.pump(6)
        new_auth = cdp.auth[before:]
        bogus = [a for a in new_auth if "__vsadmin_" in a.get("url", "")]
        check("切换账号触发 Basic 重新认证", bool(bogus),
              f"challenges={len(new_auth)} bogus={len(bogus)}")
        check("重新认证挑战来自服务器", all(a.get("source") == "Server" for a in bogus) if bogus else False,
              ",".join(sorted({a.get("source", "") for a in bogus})))
    finally:
        if cdp:
            cdp.close()
        if viewer:
            viewer.close()
        admin_server.shutdown()
        viewer_server.shutdown()
        try:
            disable_viewer()
        except Exception:
            pass

    failed = [c for c in CHECKS if not c["ok"]]
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps({"total": len(CHECKS), "failed": len(failed), "checks": CHECKS},
                                 ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed -> {REPORT}")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
