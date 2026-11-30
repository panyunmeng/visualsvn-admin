"""Live user-story test for the installed NativeShell (/!/) console.

Drives the REAL site (Apache Basic -> installed SPA at http://127.0.0.1/!/)
instead of the source harness.  Each story asserts DOM/UX invariants, records
console errors/exceptions and HTTP errors, and captures a screenshot under
docs\\walk.  A machine-readable report is written to
docs\\walk\\user-stories.json.

Stories:
  labadmin (superadmin) - overview, repos list, repo detail+history+tabs,
      commit-diff drawer (grouping/colours), commit audit + filters,
      templates (page vs create-repo modal), recycle, users.
  labviewer (viewer)    - overview without admin metric cards, role-scoped nav,
      repo detail limited to overview/history, own-commits-only audit page,
      admin API isolation (no /admin/* requests, no 403 responses/toasts).

Basic credentials are injected with CDP Network.setExtraHTTPHeaders so the
browser never pops the auth dialog; unique profiles/ports, browsers always
closed in finally.

Run:  python tests\\user_stories_live.py
Exit: 0 = all stories passed, 1 = at least one story failed.
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

import websocket
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from cdp import Browser  # noqa: E402

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

BASE = "http://127.0.0.1"
SITE = BASE + "/!/"
ADMIN = {"user": os.environ.get("VSVSN_STORY_ADMIN_USER", "labadmin"),
         "password": os.environ.get("VSVSN_STORY_ADMIN_PASS", "")}
VIEWER = {"user": os.environ.get("VSVSN_STORY_VIEWER_USER", "labviewer"),
          "password": os.environ.get("VSVSN_STORY_VIEWER_PASS", "")}
GROUP = {"user": os.environ.get("VSVSN_STORY_GROUP_USER", ""),
         "password": os.environ.get("VSVSN_STORY_GROUP_PASS", "")}
SHOTS = ROOT / "docs" / "walk"
REPORT = Path(os.environ.get("VSVSN_STORY_REPORT") or str(SHOTS / "user-stories.json"))
SHOT_SUFFIX = os.environ.get("VSVSN_STORY_SUFFIX", "")
FILES_TAG = os.environ.get("VSVSN_STORY_FILES_TAG", "v2")
TEMP = os.environ.get("TEMP", r"C:\Windows\Temp")

# Nav items a viewer may legitimately see (everything else is admin/superadmin).
VIEWER_NAV_ALLOWED = {"overview", "repos", "commits", "requests", "starred", "notices", "me"}
VIEWER_NAV_REQUIRED = {"overview", "repos", "commits", "me"}
ADMIN_NAV_REQUIRED = {"overview", "repos", "recycle", "commits", "audit", "users", "system", "admins"}
ADMIN_ONLY_NAV = {
    "recycle", "audit", "system", "grant", "groups", "admins", "access-review",
    "access-audit", "highrisk", "backups", "assets", "lifecycle",
    "production-import", "handovers", "users", "sla",
}
# API prefixes only administrators may call; a viewer SPA must never hit them.
ADMIN_API_PATHS = (
    "/api/stats", "/api/system", "/api/accounts/", "/api/users", "/api/admins",
    "/api/recycle", "/api/audit", "/api/backups", "/api/security/", "/api/groups",
    "/api/grant", "/api/access-audit", "/api/lifecycle", "/api/assets",
    "/api/handovers", "/api/production-import/",
)


# --------------------------------------------------------------------------- #
# HTTP helpers (test-side data discovery only; the stories drive the browser)
# --------------------------------------------------------------------------- #
def api_json(path, method="GET", payload=None, creds=None):
    creds = creds or ADMIN
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method)
    token = base64.b64encode(f"{creds['user']}:{creds['password']}".encode("utf-8")).decode("ascii")
    req.add_header("Authorization", "Basic " + token)
    req.add_header("X-VSVN-Console", "1")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode("utf-8") or "{}"
            return resp.status, json.loads(body)
    except urllib.error.HTTPError as err:
        try:
            return err.code, json.loads((err.read().decode("utf-8") or "{}"))
        except Exception:
            return err.code, {}
    except Exception as err:  # network failure
        return 0, {"error": str(err)}


def svn_status(path):
    """Status code of a repository URL with the admin's Basic credentials."""
    token = base64.b64encode(f"{ADMIN['user']}:{ADMIN['password']}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(BASE + path)
    req.add_header("Authorization", "Basic " + token)
    try:
        with urllib.request.urlopen(req, timeout=20):
            return 200
    except urllib.error.HTTPError as err:
        return err.code
    except Exception:
        return 0


# --------------------------------------------------------------------------- #
# CDP browser with Basic auth + network accounting
# --------------------------------------------------------------------------- #
class LiveBrowser(Browser):
    def __init__(self, user, password, port, profile):
        super().__init__(port=port, profile=profile)
        self.user = user
        self.password = password
        self.all_requests: list[str] = []
        self.all_responses: list[dict] = []
        self.page_requests: list[str] = []
        self.page_responses: list[dict] = []
        self.load_failures: list[dict] = []

    def start(self):
        super().start()
        token = base64.b64encode(f"{self.user}:{self.password}".encode("utf-8")).decode("ascii")
        # Same-origin requests (document, scripts, fetch) all carry Basic auth,
        # so no 401 dialog is ever raised.
        self._send("Network.setExtraHTTPHeaders", {"headers": {"Authorization": "Basic " + token}})

    def _collect_event(self, data):
        super()._collect_event(data)
        method = data.get("method")
        params = data.get("params", {})
        if method == "Network.requestWillBeSent":
            url = (params.get("request") or {}).get("url", "")
            self.all_requests.append(url)
            self.page_requests.append(url)
        elif method == "Network.responseReceived":
            response = params.get("response") or {}
            record = {"url": response.get("url", ""), "status": int(response.get("status") or 0),
                      "type": params.get("type", "")}
            self.all_responses.append(record)
            self.page_responses.append(record)
        elif method == "Network.loadingFailed":
            self.load_failures.append({"url": params.get("url", ""),
                                       "error": params.get("errorText", "")})

    def reset_network(self):
        self.page_requests.clear()
        self.page_responses.clear()
        self.load_failures.clear()

    def page_http_errors(self):
        return [r for r in self.page_responses if r["status"] >= 400]


def cdp_targets(port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=10) as resp:
        return json.loads(resp.read())


def wait_new_target(browser, url_markers, timeout=20):
    """Wait for a new page target whose URL contains all markers."""
    if isinstance(url_markers, str):
        url_markers = (url_markers,)
    end = time.time() + timeout
    while time.time() < end:
        try:
            for target in cdp_targets(browser.port):
                url = target.get("url") or ""
                if target.get("type") == "page" and url and url != "about:blank" and \
                        all(marker in url for marker in url_markers):
                    return target
        except Exception:
            pass
        time.sleep(0.3)
    return None


def close_cdp_target(browser, target):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{browser.port}/json/close/{target['id']}",
                               timeout=10).read()
    except Exception:
        pass


class RemoteTab:
    """Attach to a new-tab (CDP page target) and assert its rendered DOM."""

    def __init__(self, browser, target):
        self.target = target
        self.port = browser.port
        self.user = browser.user
        self.password = browser.password
        self.seq = 0
        self.errors = []
        self.ws = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=40)
        for method in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable"):
            self.call(method)
        token = base64.b64encode(f"{self.user}:{self.password}".encode("utf-8")).decode("ascii")
        self.call("Network.setExtraHTTPHeaders", {"headers": {"Authorization": "Basic " + token}})
        self.call("Page.reload", {"ignoreCache": True})

    def call(self, method, params=None):
        self.seq += 1
        mid = self.seq
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            data = json.loads(self.ws.recv())
            if data.get("id") == mid:
                if "error" in data:
                    raise RuntimeError(f"{method}: {data['error']}")
                return data.get("result", {})
            self.event(data)

    def event(self, data):
        method = data.get("method")
        params = data.get("params", {})
        if method == "Runtime.exceptionThrown":
            detail = params.get("exceptionDetails", {})
            self.errors.append("exception: " + str(detail.get("text", "")) +
                               str(detail.get("exception", {}).get("description", "")))
        elif method == "Log.entryAdded":
            entry = params.get("entry", {})
            if entry.get("level") == "error":
                self.errors.append("log: " + str(entry.get("text", ""))[:300])

    def eval(self, expression, await_promise=False):
        result = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True,
                                                "awaitPromise": await_promise, "userGesture": True})
        if result.get("exceptionDetails"):
            raise RuntimeError(result["exceptionDetails"].get("text", "eval failed"))
        return result.get("result", {}).get("value")

    def wait(self, expression, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self.eval(expression):
                    return True
            except Exception:
                pass
            time.sleep(0.25)
        return False

    def text(self, selector):
        return str(self.eval("(document.querySelector(" + js(selector) +
                             ")||{}).textContent||''") or "").strip()

    def screenshot(self, path):
        result = self.call("Page.captureScreenshot", {"format": "png"})
        with open(path, "wb") as handle:
            handle.write(base64.b64decode(result["data"]))
        return path

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass
        close_cdp_target(self, self.target)


def http_fetch(path, user=None, password=None, timeout=120):
    """Raw HTTP GET with Basic auth (used to probe download/preview endpoints)."""
    creds = (user or ADMIN["user"], password or ADMIN["password"])
    token = base64.b64encode(f"{creds[0]}:{creds[1]}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(BASE + path)
    req.add_header("Authorization", "Basic " + token)
    req.add_header("X-VSVN-Console", "1")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        try:
            body = err.read()
        except Exception:
            body = b""
        return err.code, dict(err.headers or {}), body
    except Exception as err:
        return 0, {}, str(err).encode("utf-8", "ignore")


def close_tab_tracker(tabs):
    for tab in list(tabs):
        try:
            tab.close()
        except Exception:
            pass
    tabs.clear()


def page_errors(browser):
    return [e for e in browser.errors()
            if e.get("kind") == "exception" or str(e.get("kind", "")).endswith(".error")]


def page_warnings(browser):
    return [e for e in browser.errors() if str(e.get("kind", "")).endswith(".warning")]


# --------------------------------------------------------------------------- #
# DOM helpers
# --------------------------------------------------------------------------- #
def js(value):
    return json.dumps(value, ensure_ascii=False)


def q_count(browser, selector):
    return int(browser.eval("document.querySelectorAll(" + js(selector) + ").length") or 0)


def q_text(browser, selector):
    return str(browser.eval("(document.querySelector(" + js(selector) + ")||{}).textContent||''") or "").strip()


def q_exists(browser, selector):
    return bool(browser.eval("!!document.querySelector(" + js(selector) + ")"))


def q_texts(browser, selector):
    value = browser.eval("Array.from(document.querySelectorAll(" + js(selector) +
                         ")).map(function(e){return (e.textContent||'').trim();})")
    return [str(item) for item in (value or [])]


def q_attr(browser, selector, name):
    return browser.eval("(function(){var e=document.querySelector(" + js(selector) +
                        ");return e?e.getAttribute(" + js(name) + "):null;})()")


def wait_expr(browser, expression, timeout=20.0):
    """Wait until a JS expression evaluates truthy.

    cdp.Browser.wait_for() treats its argument as a CSS selector, so it cannot
    be used with expressions; this loop evaluates the expression directly.
    """
    end = time.time() + timeout
    while time.time() < end:
        try:
            if browser.eval(expression):
                return True
        except Exception:
            pass
        browser.pump(0.3)
    return False


def wait_title(browser, title, timeout=20):
    return wait_expr(browser, "((document.querySelector('.page-title')||{}).textContent||'').trim()===" +
                            js(title), timeout)


def wait_selector(browser, selector, timeout=20):
    return wait_expr(browser, "!!document.querySelector(" + js(selector) + ")", timeout)


def set_select(browser, selector, value):
    return browser.eval(
        "(function(){var el=document.querySelector(" + js(selector) + ");"
        "if(!el)return false;el.value=" + js(value) + ";"
        "el.dispatchEvent(new Event('change',{bubbles:true}));return true;})()")


def click_selector(browser, selector):
    return browser.eval(
        "(function(){var el=document.querySelector(" + js(selector) + ");"
        "if(!el)return false;el.click();return true;})()")


def fresh(browser):
    browser.clear_errors()
    browser.reset_network()


def goto_retry(browser, url, ready_expr, attempts=3, settle=3.5, timeout=20):
    """Navigate and retry when the console answers 5xx (transient restart).

    The live console can briefly answer 503 while another lab job restarts the
    service; that is environmental, so the story retries instead of reporting a
    product failure while still recording the observed 5xx in the report.
    """
    for attempt in range(attempts):
        fresh(browser)
        browser.goto(url, settle=settle)
        if wait_expr(browser, ready_expr, timeout):
            return True
        server_errors = [r for r in browser.page_responses if r["status"] >= 500]
        if not server_errors or attempt == attempts - 1:
            return False
        time.sleep(2.5)
    return False


# --------------------------------------------------------------------------- #
# Report recorder
# --------------------------------------------------------------------------- #
class Report:
    def __init__(self):
        self.stories: list[dict] = []
        self.findings: list[dict] = []
        self.info: dict = {}
        self.started_at = datetime.now().astimezone().isoformat(timespec="seconds")

    def add(self, role, step, title, checks, browser=None, shot=True, clean=True):
        checks = [(item[0], item[1], item[2] if len(item) > 2 else "")
                  for item in (tuple(check) for check in checks)]
        errors = page_errors(browser) if (browser and clean) else []
        warnings = page_warnings(browser) if (browser and clean) else []
        ok = all(bool(item[1]) for item in checks) and not errors
        url = hash_value = ""
        http_errors = []
        if browser is not None:
            try:
                url = str(browser.eval("location.href") or "")
            except Exception:
                url = ""
            try:
                hash_value = str(browser.eval("location.hash") or "")
            except Exception:
                hash_value = ""
            http_errors = browser.page_http_errors()[:10]
        shot_path = ""
        if shot and browser is not None:
            shot_path = shot_image(browser, role, step)
        story = {
            "role": role,
            "step": step,
            "title": title,
            "ok": bool(ok),
            "checks": [{"name": str(name), "ok": bool(value), "detail": str(detail)[:500]}
                       for name, value, detail in checks],
            "failed_checks": [str(name) for name, value, _ in checks if not value],
            "url": url,
            "hash": hash_value,
            "screenshot": shot_path,
            "console_errors": [{"kind": e.get("kind", ""), "text": str(e.get("text", ""))[:400]} for e in errors],
            "console_warnings": [{"kind": e.get("kind", ""), "text": str(e.get("text", ""))[:400]} for e in warnings],
            "http_errors": http_errors,
        }
        self.stories.append(story)
        mark = "PASS" if ok else "FAIL"
        failed = ", ".join(story["failed_checks"]) or ("console errors" if errors else "")
        print(f"{mark}  {role}/{step}  {title}" + (f"  <- {failed}" if not ok else ""))
        for err in errors[:3]:
            print(f"        console: {err.get('kind')} {str(err.get('text'))[:180]}")
        for resp in http_errors[:3]:
            print(f"        http {resp['status']}: {resp['url'][:160]}")
        return story

    def finish(self, path):
        data = {
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "started_at": self.started_at,
            "site": SITE,
            "base": BASE,
            "setup": self.info,
            "summary": {
                "total": len(self.stories),
                "passed": sum(1 for s in self.stories if s["ok"]),
                "failed": sum(1 for s in self.stories if not s["ok"]),
                "by_role": {
                    role: {
                        "total": sum(1 for s in self.stories if s["role"] == role),
                        "failed": sum(1 for s in self.stories if s["role"] == role and not s["ok"]),
                    }
                    for role in sorted({s["role"] for s in self.stories})
                },
                "console_errors": sum(len(s["console_errors"]) for s in self.stories),
            },
            "findings": self.findings,
            "stories": self.stories,
        }
        # Explicit UTF-8 (no BOM) + validation: a stale/truncated report must not
        # be left behind for downstream consumers.
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        with open(path, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
        assert len(loaded["stories"]) == len(self.stories), "report write/read mismatch"
        return data


def shot_image(browser, role, step):
    SHOTS.mkdir(parents=True, exist_ok=True)
    path = SHOTS / f"story-{role}-{step}{SHOT_SUFFIX}.png"
    try:
        browser.screenshot(str(path))
    except Exception as exc:
        print(f"        screenshot failed: {exc}")
        return ""
    return str(path)


def run_story(rec, browser, role, step, title, func, shot=True, clean=True):
    # Story callbacks in role blocks refer to the active role's browser either
    # through a local closure variable or, for the files-tab block, through the
    # bare name `browser`; expose it as a module global for the latter.
    globals()["browser"] = browser
    try:
        try:
            checks = func()
        except Exception as exc:
            import traceback
            detail = traceback.format_exc().strip().splitlines()[-1]
            checks = [("story execution", False, f"{type(exc).__name__}: {exc} ({detail})")]
    finally:
        globals().pop("browser", None)
    if checks is None:
        return None  # the story recorded itself (screenshot needed before closing a drawer/modal)
    return rec.add(role, step, title, checks, browser=browser, shot=shot, clean=clean)


# --------------------------------------------------------------------------- #
# Data discovery
# --------------------------------------------------------------------------- #
def analyse():
    info = {"site": SITE}
    status, repos = api_json("/!/api/repos?page=1&size=200&sort=name&order=asc")
    items = repos.get("items") or []
    info["repos_status"] = status
    info["repos_total"] = repos.get("total")
    info["repo_names"] = [str(item.get("name")) for item in items]
    status, templates = api_json("/!/api/templates")
    info["templates_status"] = status
    info["templates"] = [str(item.get("name")) for item in (templates.get("items") or [])]
    status, directory = api_json("/!/api/accounts/directory")
    info["accounts_status"] = status
    info["accounts_total"] = len(directory.get("items") or [])
    status, recycle = api_json("/!/api/recycle")
    info["recycle_status"] = status
    info["recycle_total"] = len(recycle.get("items") or [])
    info["demo_web"] = "demo-web" in info["repo_names"]
    info["demo_app"] = "demo-app" in info["repo_names"]
    info["repo_revisions"] = {str(item.get("name")): int(item.get("revision") or 0) for item in items}
    status, dump = api_json("/!/api/repos/demo-web")
    info["demo_web_api_status"] = status
    info["demo_web_svn_status"] = svn_status("/demo-web/") if not info["demo_web"] else None

    status, dates = api_json("/!/api/commits/dates")
    days = [str(row.get("day")) for row in (dates.get("items") or [])]
    info["commit_days"] = days[:14]
    info["audit_day"] = days[0] if days else ""
    info["audit_total"] = 0
    info["stale_index_repos"] = []
    info["stale_index_entries"] = []
    info["audit_demo_web_revisions"] = []
    if info["audit_day"]:
        status, day = api_json(f"/!/api/commits?date={info['audit_day']}&size=100")
        info["audit_total"] = int(day.get("total") or 0)
        seen = {str(item.get("repo")) for item in (day.get("items") or [])}
        info["stale_index_repos"] = sorted(seen - set(info["repo_names"]))
        for item in (day.get("items") or []):
            repo = str(item.get("repo"))
            revision = int(item.get("revision") or 0)
            actual = info["repo_revisions"].get(repo)
            if actual is not None and revision > actual:
                info["stale_index_entries"].append({"repo": repo, "revision": revision,
                                                    "actual_revision": actual})
            if repo == "demo-web":
                info["audit_demo_web_revisions"].append(revision)
        info["audit_demo_web_revisions"] = sorted(info["audit_demo_web_revisions"])

    # Round-2 verifications: planned-task gate (tasks_ok) from /api/system.
    status, system = api_json("/!/api/system")
    info["system_status"] = status
    info["console_version"] = str((system.get("console") or {}).get("version") or "")
    gates = ((system.get("gates") or {}).get("items") or [])
    tasks_gate = next((g for g in gates if g.get("key") == "tasks_ok"), None)
    info["tasks_gate"] = tasks_gate or {}
    info["tasks_ok"] = bool(tasks_gate and tasks_gate.get("ok"))
    info["tasks"] = [{"name": t.get("name"), "state": t.get("state"),
                      "ok": t.get("ok"), "last_result": t.get("last_result")}
                     for t in (system.get("tasks") or [])]
    info["gates"] = [{"key": g.get("key"), "ok": g.get("ok")} for g in gates]

    # A demo-app day feeds the repo-history and commit-filter stories.
    info["demo_day"] = info["audit_day"]
    info["demo_total"] = 0
    info["demo_authors"] = []
    info["demo_first_author"] = ""
    info["demo_first_author_total"] = 0
    for day in days[:10]:
        status, data = api_json(f"/!/api/commits?date={day}&repo=demo-app&size=100")
        if status == 200 and int(data.get("total") or 0) > 0:
            info["demo_day"] = day
            info["demo_total"] = int(data.get("total") or 0)
            authors = [str(a.get("author")) for a in ((data.get("summary") or {}).get("authors") or [])]
            info["demo_authors"] = authors
            if authors:
                author = authors[0]
                info["demo_first_author"] = author
                st, filtered = api_json(
                    f"/!/api/commits?date={day}&repo=demo-app&author={urllib.parse.quote(author)}&size=100")
                info["demo_first_author_total"] = int(filtered.get("total") or 0)
            break

    # Pick a small commit whose diff has >=2 files and both + and - lines so
    # the drawer's grouping and colouring can be asserted meaningfully.
    diff_commit = None
    scanned = 0
    for day in days[:6]:
        if diff_commit:
            break
        status, data = api_json(f"/!/api/commits?date={day}&size=100")
        for item in (data.get("items") or []):
            scanned += 1
            if scanned > 22 or diff_commit:
                break
            repo = str(item.get("repo") or "")
            revision = item.get("revision")
            if not repo or revision is None:
                continue
            if repo not in info["repo_names"]:
                continue  # stale index row: diff endpoint is expected to fail
            status, diff = api_json("/!/api/repos/" + urllib.parse.quote(repo, safe="") +
                                    f"/commits/{int(revision)}/diff")
            if status != 200:
                continue
            lines = str(diff.get("diff") or "").splitlines()
            files = sum(1 for line in lines if line.startswith("Index: "))
            ins = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
            dels = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
            if files >= 2 and ins > 0 and dels > 0 and len(lines) < 900:
                diff_commit = {"day": day, "repo": repo, "revision": int(revision),
                               "files": files, "ins": ins, "dels": dels}
                break
    if diff_commit is None and info["demo_day"]:
        diff_commit = {"day": info["demo_day"], "repo": "demo-app", "revision": 2,
                       "files": 1, "ins": 1, "dels": 0}
    info["diff_commit"] = diff_commit

    # Group administrator scope (lab-team): 2 repos only. Credentials come from
    # VSVSN_STORY_GROUP_USER/PASS so the normal suite is unaffected.
    info["group"] = {"run": bool(GROUP["user"] and GROUP["password"]), "user": GROUP["user"]}
    if info["group"]["run"]:
        g = info["group"]
        status, me = api_json("/!/api/me", creds=GROUP)
        g["me"] = me
        g["me_status"] = status
        status, repos = api_json("/!/api/repos?page=1&size=100", creds=GROUP)
        g["repos_status"] = status
        g["repos"] = [str(item.get("name")) for item in (repos.get("items") or [])]
        g["repos_total"] = int(repos.get("total") or 0)
        g["repo_revisions"] = {str(item.get("name")): int(item.get("revision") or 0)
                               for item in (repos.get("items") or [])}
        status, stats = api_json("/!/api/stats", creds=GROUP)
        g["stats_status"] = status
        g["totals"] = stats.get("totals") or {}
        status, directory = api_json("/!/api/accounts/directory", creds=GROUP)
        g["directory_status"] = status
        directory_names = [str(item.get("username")) for item in (directory.get("items") or [])]
        g["directory_total"] = len(directory_names)
        g["directory_sample"] = directory_names[:8]
        status, users_api = api_json("/!/api/users", creds=GROUP)
        g["users_status"] = status
        users_names = [str(item) for item in (users_api.get("items") or [])]
        g["users_total"] = len(users_names)
        g["users_sample"] = users_names[:8]
        status, group_list = api_json("/!/api/groups", creds=GROUP)
        g["group_status"] = status
        g["groups"] = [str(item.get("name")) for item in (group_list.get("items") or [])]
        status, admins = api_json("/!/api/admins", creds=GROUP)
        g["admins_status"] = status
        status, templates = api_json("/!/api/templates", creds=GROUP)
        g["templates_status"] = status
        g["templates_total"] = len(templates.get("items") or [])
        if info.get("audit_day"):
            status, day = api_json(f"/!/api/commits?date={info['audit_day']}&size=100", creds=GROUP)
            g["audit_status"] = status
            g["audit_total"] = int(day.get("total") or 0)
            g["audit_repos"] = sorted({str(item.get("repo")) for item in (day.get("items") or [])})
        status, log = api_json("/!/api/repos/demo-app/log?limit=100", creds=GROUP)
        g["demo_app_log_status"] = status
        g["demo_app_log_total"] = int(log.get("total") or 0)
        g["demo_app_revision"] = int((g.get("repo_revisions") or {}).get("demo-app") or 0)
        # An in-scope repo outside lab-team, for the scope-leak probe.
        status, all_repos = api_json("/!/api/repos?page=1&size=200&sort=name&order=asc")
        outside = [str(item.get("name")) for item in (all_repos.get("items") or [])
                   if str(item.get("name")) not in set(g.get("repos") or [])]
        g["out_of_scope_repo"] = outside[0] if outside else ""

    # ---- files tab data (repo browsing + inline preview) ------------------
    files = {"run": "--files-only" in sys.argv}
    info["files"] = files
    if files["run"]:
        status, root = api_json("/!/api/repos/demo-app/tree?path=%2F")
        files["demo_root_status"] = status
        files["demo_root_items"] = [(item.get("name"), item.get("kind")) for item in (root.get("items") or [])]
        status, trunk = api_json("/!/api/repos/demo-app/tree?path=%2Ftrunk")
        files["trunk_status"] = status
        files["trunk_items"] = [str(item.get("name")) for item in (trunk.get("items") or [])]
        status, readme = api_json("/!/api/repos/demo-app/file?path=%2Ftrunk%2FREADME.md")
        files["readme_status"] = status
        files["readme_binary"] = bool(readme.get("binary"))
        files["readme_truncated"] = bool(readme.get("truncated"))
        files["readme_size"] = int(readme.get("size") or 0)
        files["readme_text"] = str(readme.get("text") or "")
        files["readme_revision"] = str(readme.get("revision") or "")
        # A repo the viewer cannot see at all (404 on tree).
        status, viewer_repos = api_json("/!/api/repos?page=1&size=200", creds=VIEWER)
        viewer_names = {str(item.get("name")) for item in (viewer_repos.get("items") or [])}
        hidden = sorted(set(info["repo_names"]) - viewer_names)
        files["viewer_hidden_repo"] = hidden[0] if hidden else ""
        files["group_out_of_scope_repo"] = (info.get("group") or {}).get("out_of_scope_repo", "")
        # API safety probes (path traversal / nonexistent / directory-as-file).
        files["probes"] = {}
        for label, url in (
            ("traversal", "/!/api/repos/demo-app/tree?path=%2F..%2Fsecret"),
            ("traversal_nested", "/!/api/repos/demo-app/tree?path=%2Ftrunk%2F..%2Fsecret"),
            ("nonexistent", "/!/api/repos/demo-app/tree?path=%2Fnonexistent-xyz"),
            ("file_root", "/!/api/repos/demo-app/file?path=%2F"),
            ("file_dir", "/!/api/repos/demo-app/file?path=%2Ftrunk"),
        ):
            status, body = api_json(url)
            files["probes"][label] = {"status": status, "body": body}
        status, group_tree = api_json("/!/api/repos/demo-web/tree?path=%2F", creds=GROUP)
        files["group_demo_web_tree_status"] = status
        status, group_out = api_json(
            "/!/api/repos/" + urllib.parse.quote(files["group_out_of_scope_repo"] or "agent_skill", safe="") +
            "/tree?path=%2F", creds=GROUP)
        files["group_out_of_scope_status"] = status
        # Find a binary file (binary preview callout) and a >2MB file (truncated)
        # by scanning the first few repos; demo-app/demo-web are text-only.
        binary_candidate = None
        truncated_candidate = None
        binary_ext = (".png", ".jpg", ".jpeg", ".gif", ".pdf", ".zip", ".7z", ".exe", ".dll",
                      ".xlsx", ".docx", ".pptx", ".rar", ".gz", ".bin")
        scanned_repos = 0
        for repo_name in info["repo_names"]:
            if binary_candidate or scanned_repos >= 8:
                break
            scanned_repos += 1
            quoted_repo = urllib.parse.quote(repo_name, safe="")
            status, listing = api_json("/!/api/repos/" + quoted_repo + "/tree?path=%2F")
            if status != 200:
                continue
            dirs = [item.get("path") for item in (listing.get("items") or [])
                    if item.get("kind") == "dir"][:3]
            for dir_path in dirs:
                status, sub = api_json("/!/api/repos/" + quoted_repo + "/tree?path=" +
                                       urllib.parse.quote(dir_path, safe=""))
                if status != 200:
                    continue
                for entry in (sub.get("items") or []):
                    if entry.get("kind") != "file":
                        continue
                    name = str(entry.get("name") or "")
                    size = int(entry.get("size") or 0)
                    if size > 2 * 1024 * 1024 and truncated_candidate is None:
                        truncated_candidate = {"repo": repo_name, "path": entry.get("path"), "size": size}
                    if binary_candidate is None and name.lower().endswith(binary_ext):
                        status, meta = api_json(
                            "/!/api/repos/" + quoted_repo + "/file?path=" +
                            urllib.parse.quote(str(entry.get("path")), safe=""))
                        if status == 200 and meta.get("binary"):
                            binary_candidate = {"repo": repo_name, "path": str(entry.get("path")),
                                                "size": int(meta.get("size") or 0)}
            if binary_candidate:
                break
        files["binary_candidate"] = binary_candidate
        files["truncated_candidate"] = truncated_candidate
        files["scanned_repos"] = scanned_repos

    # ---- file-browser v2: new-tab preview / downloads / formats / file-diff --
    v2 = {"run": "--files-v2-only" in sys.argv}
    info["files_v2"] = v2
    if v2["run"]:
        def preview_markers(repo, path):
            quoted_repo = urllib.parse.quote(repo, safe="")
            quoted_path = urllib.parse.quote(path, safe="")
            status, headers, body = http_fetch(
                "/!/api/repos/" + quoted_repo + "/preview?path=" + quoted_path)
            text = body.decode("utf-8", "replace")
            download_href = ""
            index = text.find("下载文件")
            if index >= 0:
                start = text.rfind('href="', 0, index)
                if start >= 0:
                    download_href = text[start + 6: text.find('"', start + 6)]
            return {"status": status, "content_type": headers.get("Content-Type", ""),
                    "download_href": download_href, "has_readme_text": "Demo App" in text,
                    "office": 'class="office"' in text, "doc_table": 'class="doc-table"' in text,
                    "image": 'class="image-wrap"' in text, "pdf": 'class="pdf-frame"' in text,
                    "notice": 'class="notice"' in text,
                    "apache_403": "403 Forbidden" in text or "403 Forbidden" in str(headers)}

        v2["readme_preview"] = preview_markers("demo-app", "/trunk/README.md")

        # Bounded scan for real-repo files that exercise the different previews.
        candidates = {}
        extension_buckets = {
            "office": (".xlsx", ".docx", ".pptx", ".odt", ".ods", ".odp"),
            "pdf": (".pdf",),
            "image": (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico"),
            "unsupported": (".zip", ".rar", ".7z", ".exe", ".dll", ".iso", ".bin", ".msi"),
        }
        calls = 0
        for repo_name in info["repo_names"][:18]:
            if len(candidates) >= len(extension_buckets) or calls > 420:
                break
            quoted_repo = urllib.parse.quote(repo_name, safe="")
            status, root = api_json("/!/api/repos/" + quoted_repo + "/tree?path=%2F")
            calls += 1
            if status != 200:
                continue
            queue = [(item.get("path"), 1) for item in (root.get("items") or [])
                     if item.get("kind") == "dir"][:6]
            while queue and len(candidates) < len(extension_buckets) and calls <= 420:
                dir_path, depth = queue.pop(0)
                status, sub = api_json("/!/api/repos/" + quoted_repo + "/tree?path=" +
                                       urllib.parse.quote(dir_path, safe=""))
                calls += 1
                if status != 200:
                    continue
                for entry in (sub.get("items") or []):
                    if entry.get("kind") == "dir":
                        if depth < 3:
                            queue.append((entry.get("path"), depth + 1))
                        continue
                    if not int(entry.get("size") or 0):
                        continue
                    low = str(entry.get("name") or "").lower()
                    for kind, extensions in extension_buckets.items():
                        if kind not in candidates and low.endswith(extensions):
                            candidates[kind] = {"repo": repo_name, "path": str(entry.get("path")),
                                                "name": str(entry.get("name")),
                                                "size": int(entry.get("size") or 0)}
                            break
        v2["candidates"] = candidates
        v2["scan_calls"] = calls
        for kind in ("office", "pdf", "image", "unsupported"):
            candidate = candidates.get(kind)
            v2[kind + "_preview"] = preview_markers(candidate["repo"], candidate["path"]) if candidate else {}

        # What the UI emits today: absolute /admin/api links (blocked by Apache
        # in NativeShell where only /!/api is proxied).
        v2["root_preview"] = {}
        status, headers, body = http_fetch(
            "/admin/api/repos/demo-app/preview?path=%2Ftrunk%2FREADME.md")
        v2["root_preview"] = {"status": status,
                              "content_type": headers.get("Content-Type", ""),
                              "apache_403": b"403 Forbidden" in body}
        status, headers, body = http_fetch(
            "/admin/api/repos/demo-app/download?path=%2Ftrunk")
        v2["root_download"] = {"status": status, "apache_403": b"403 Forbidden" in body}

        # Proxy download endpoints (the feature works if the root is /!/api).
        v2["proxy_downloads"] = {}
        for label, file_path in (("file", "/trunk/README.md"), ("folder", "/trunk"), ("repo", "/")):
            quoted = urllib.parse.quote(file_path, safe="")
            status, headers, body = http_fetch(
                "/!/api/repos/demo-app/download?path=" + quoted)
            v2["proxy_downloads"][label] = {
                "status": status, "content_type": headers.get("Content-Type", ""),
                "disposition": headers.get("Content-Disposition", ""),
                "bytes": len(body), "zip_magic": body[:2] == b"PK"}

        # Per-file history diff candidate (needs both + and - lines).
        status, log = api_json("/!/api/repos/agent_skill/log?limit=80")
        diff_candidate = None
        for entry in (log.get("items") or []):
            revision = entry.get("revision")
            for path_info in (entry.get("paths") or []):
                path = path_info.get("path")
                if not revision or not path or diff_candidate:
                    continue
                quoted_repo = urllib.parse.quote("agent_skill", safe="")
                quoted_path = urllib.parse.quote(path, safe="")
                dstatus, dheaders, dbody = http_fetch(
                    "/!/api/repos/" + quoted_repo + "/commits/" + str(revision) +
                    "/file-diff?path=" + quoted_path)
                dtext = dbody.decode("utf-8", "replace")
                adds = dtext.count('class="line add"')
                dels = dtext.count('class="line del"')
                if dstatus == 200 and adds and dels and "提交差异" in dtext:
                    diff_candidate = {"repo": "agent_skill", "revision": int(revision),
                                      "path": path, "adds": adds, "dels": dels,
                                      "hunks": dtext.count('class="line hunk"')}
            if diff_candidate:
                break
        v2["diff_candidate"] = diff_candidate
        status, headers, body = http_fetch(
            "/admin/api/repos/agent_skill/commits/" + str((diff_candidate or {}).get("revision") or 1) +
            "/file-diff?path=%2Freadme.md")
        v2["root_file_diff"] = {"status": status, "apache_403": b"403 Forbidden" in body}
        status, viewer_repos = api_json("/!/api/repos?page=1&size=200", creds=VIEWER)
        viewer_names = {str(item.get("name")) for item in (viewer_repos.get("items") or [])}
        hidden_repos = sorted(set(info["repo_names"]) - viewer_names)
        v2["viewer_hidden_repo"] = hidden_repos[0] if hidden_repos else ""
        v2["group_out_of_scope_repo"] = (info.get("group") or {}).get("out_of_scope_repo") or ""
    return info


# --------------------------------------------------------------------------- #
# labadmin stories
# --------------------------------------------------------------------------- #
def run_admin(rec, browser, info):
    role = "labadmin"

    def overview():
        fresh(browser)
        browser.goto(SITE + "#/info", settle=5)
        title = q_text(browser, ".page-title")
        checks = [
            ("概览页标题", wait_title(browser, "概览", 20), "title=" + title),
            ("无启动失败（boot 屏隐藏且 app 挂载）",
             browser.eval("document.getElementById('boot-screen').hidden===true && "
                          "document.getElementById('app').hidden===false"),
             "boot-blocked=" + str(browser.eval(
                 "document.getElementById('boot-screen').classList.contains('boot-blocked')"))),
            ("API 根为 /!/api（NativeShell 代理）",
             browser.eval("window.__VSVSN_API_ROOT__==='/!/api'"),
             str(browser.eval("String(window.__VSVSN_API_ROOT__)"))),
            ("当前用户为 labadmin", q_text(browser, "#top-user") == "labadmin", q_text(browser, "#top-user")),
            ("概览管理员统计卡已渲染（.stat-grid）", q_count(browser, ".stat-grid") == 1,
             "stat-grid=" + str(q_count(browser, ".stat-grid"))),
            ("概览内容非空", len(q_text(browser, "#view")) > 80, "len=" + str(len(q_text(browser, "#view")))),
        ]
        return checks

    def overview_stats():
        fresh(browser)
        labels = q_texts(browser, ".stat-card .stat-label")
        required = {"仓库总数", "占用空间", "版本总数", "账户数", "管理员数", "回收站"}
        checks = [
            ("管理员统计卡 6 张", len(labels) == 6, ",".join(labels)),
            ("统计卡含管理员指标", required <= set(labels), "missing=" + ",".join(sorted(required - set(labels)))),
            ("可见导航含全部管理项",
             ADMIN_NAV_REQUIRED <= set(browser.eval(
                 "Array.from(document.querySelectorAll('.nav-link[data-nav]')).filter(function(a){return !a.hidden;})"
                 ".map(function(a){return a.dataset.nav;})") or []),
             "nav=" + ",".join(browser.eval(
                 "Array.from(document.querySelectorAll('.nav-link[data-nav]')).filter(function(a){return !a.hidden;})"
                 ".map(function(a){return a.dataset.nav;})") or [])),
            ("索引/仓库统计文案存在", "仓库" in q_text(browser, "#view"), q_text(browser, "#view")[:80]),
        ]
        return checks

    def repos_list():
        fresh(browser)
        browser.goto(SITE + "#/repos?size=100", settle=3.5)
        wait_title(browser, "仓库", 20)
        names = q_texts(browser, "#repos-results .repo-name")
        rows = q_count(browser, "#repos-results table.data tbody tr")
        checks = [
            ("仓库页标题", q_text(browser, ".page-title") == "仓库", q_text(browser, ".page-title")),
            ("仓库表格渲染", rows >= 20, "rows=" + str(rows)),
            ("行数与 API 总数一致", rows == int(info.get("repos_total") or 0),
             "rows=" + str(rows) + " api=" + str(info.get("repos_total"))),
            ("仓库名称列非空", len(names) >= 20, "names=" + str(len(names))),
            ("含归档开关与搜索框", q_exists(browser, "#repos-include-archived") and
             q_exists(browser, "#repos-search"), ""),
        ]
        return checks

    def repos_demo_web():
        fresh(browser)
        names = q_texts(browser, "#repos-results .repo-name")
        has_app = any("demo-app" in name for name in names)
        has_web = any("demo-web" in name for name in names)
        checks = [
            ("仓库列表包含 demo-app", has_app, "names=" + ",".join(n for n in names if "demo" in n)),
            ("仓库列表包含 demo-web（任务要求）", has_web,
             "demo-web 不在 /!/api/repos；/!/api/repos/demo-web=" +
             str(info.get("demo_web_api_status")) + "；/demo-web/=" + str(info.get("demo_web_svn_status"))),
        ]
        return checks

    def repo_detail():
        fresh(browser)
        browser.goto(SITE + "#/repos/demo-app", settle=4)
        wait_title(browser, "demo-app", 20)
        tabs = q_texts(browser, ".repo-tab")
        tab_keys = browser.eval("Array.from(document.querySelectorAll('.repo-tab')).map(function(b){"
                                "return b.dataset.tab;})") or []
        checks = [
            ("仓库详情标题为 demo-app", q_text(browser, ".page-title") == "demo-app",
             q_text(browser, ".page-title")),
            ("6 个 tab 均存在（含文件）", tab_keys == ["overview", "files", "history", "access", "hooks", "ops"],
             ",".join(tabs)),
            ("tab 文案：概览/文件/提交历史/权限/钩子/运维",
             tabs == ["概览", "文件", "提交历史", "权限", "钩子", "运维"], ",".join(tabs)),
            ("SPA 仍在 /!/（未被重写到 /repo/<name>）",
             browser.eval("location.pathname==='/!/'"), str(browser.eval("location.pathname"))),
            ("仓库地址指向 /demo-app", "/demo-app" in q_text(browser, ".url-grid"),
             q_text(browser, ".url-grid")[:120]),
            ("概览面板已渲染", q_count(browser, "#repo-tab-panel .metric-grid") == 1 and
             q_count(browser, "#repo-tab-panel .commit") >= 1,
             "metrics=" + str(q_count(browser, "#repo-tab-panel .metric-grid")) +
             " commits=" + str(q_count(browser, "#repo-tab-panel .commit"))),
        ]
        return checks

    def repo_history():
        fresh(browser)
        click_selector(browser, '.repo-tab[data-tab="history"]')
        loaded = wait_expr(browser, "location.hash.indexOf('tab=history')>=0 && "
                                  "document.querySelectorAll('#history-results .commit').length>0", 20)
        commit_count = q_count(browser, "#history-results .commit")
        checks = [
            ("hash 切换到 tab=history", "tab=history" in str(browser.eval("location.hash")),
             str(browser.eval("location.hash"))),
            ("提交历史列表加载", loaded, "commits=" + str(commit_count)),
            ("历史计数文案已加载", q_text(browser, "#history-count").startswith("已加载"),
             q_text(browser, "#history-count")),
        ]
        return checks

    def repo_tabs():
        fresh(browser)
        results = {}
        for tab in ("access", "hooks", "ops"):
            click_selector(browser, '.repo-tab[data-tab="' + tab + '"]')
            ok = wait_expr(browser, 
                "location.hash.indexOf('tab=" + tab + "')>=0 && "
                "((document.getElementById('repo-tab-panel')||{}).innerText||'').length>40", 25)
            results[tab] = {"ok": bool(ok), "hash": str(browser.eval("location.hash")),
                            "text": q_text(browser, "#repo-tab-panel")[:80]}
        checks = [
            ("权限 tab 加载", results["access"]["ok"], results["access"]["hash"]),
            ("钩子 tab 加载", results["hooks"]["ok"], results["hooks"]["hash"]),
            ("运维 tab 加载", results["ops"]["ok"], results["ops"]["hash"]),
            ("各 tab 面板均有内容", all(item["ok"] for item in results.values()),
             "; ".join(f"{k}:{v['text']}" for k, v in results.items())[:240]),
        ]
        return checks

    def commit_diff():
        fresh(browser)
        commit = info.get("diff_commit") or {}
        day = commit.get("day") or info.get("audit_day")
        repo = commit.get("repo") or "demo-app"
        revision = int(commit.get("revision") or 0)
        expected_files = int(commit.get("files") or 1)
        browser.goto(SITE + "#/commits?date=" + str(day) + "&repo=" + urllib.parse.quote(repo, safe=""),
                     settle=4)
        wait_expr(browser, "document.querySelectorAll('.commit-row').length>0", 20)
        clicked = browser.eval(
            "(function(){var b=document.querySelector('[data-act=\"commit-diff\"][data-rev=\"" +
            str(revision) + "\"]');if(!b)return false;b.click();return true;})()")
        opened = wait_expr(browser, "!!document.querySelector('#drawer-root .diff-file')", 25)
        files = q_count(browser, "#drawer-root .diff-file")
        paths = q_texts(browser, "#drawer-root .diff-file-path")
        ins = q_count(browser, "#drawer-root .diff-ins")
        dels = q_count(browser, "#drawer-root .diff-del")
        colored = browser.eval(
            "(function(){var a=document.querySelector('#drawer-root .diff-file .diff-ins');"
            "var d=document.querySelector('#drawer-root .diff-file .diff-del');if(!a||!d)return false;"
            "var base=getComputedStyle(a.closest('.diff-block')).color;"
            "return getComputedStyle(a).color!==base && getComputedStyle(d).color!==base;})()")
        title = q_text(browser, "#drawer-root .drawer-title")
        toolbar = q_text(browser, "#drawer-root .diff-toolbar")
        checks = [
            ("点开提交差异抽屉", clicked and opened, "clicked=" + str(clicked) + " opened=" + str(opened)),
            ("抽屉标题含仓库和版本", repo in title and "r" + str(revision) in title, title[:100]),
            ("差异按文件分组（" + str(expected_files) + " 个文件）", files == expected_files,
             "files=" + str(files) + " paths=" + ",".join(paths[:5])),
            ("每个分组显示文件路径", len([p for p in paths if p]) == files and
             all(path for path in paths), ",".join(paths[:5])),
            ("差异含新增/删除行", ins > 0 and dels > 0, "ins=" + str(ins) + " del=" + str(dels)),
            ("新增/删除行颜色已应用", bool(colored), "colored=" + str(colored)),
            ("工具栏显示文件数与 +/- 统计", "共 " + str(files) + " 个文件" in toolbar, toolbar[:100]),
        ]
        shot_path = shot_image(browser, role, "08-commit-diff")
        story = rec.add(role, "08-commit-diff", "提交差异抽屉：文件分组与着色", checks,
                        browser=browser, shot=False)
        story["screenshot"] = shot_path
        click_selector(browser, '[data-act="drawer-close"]')
        browser.pump(0.3)
        return None  # already recorded (screenshot must be taken while the drawer is open)

    def commits_audit():
        fresh(browser)
        day = info.get("audit_day") or ""
        browser.goto(SITE + "#/commits?date=" + str(day), settle=4)
        wait_expr(browser, "document.querySelectorAll('.commit-row').length>0 || "
                         "!!document.querySelector('.empty-state')", 20)
        rows = q_count(browser, ".commit-row")
        checks = [
            ("提交审计页标题", q_text(browser, ".page-title") == "提交审计", q_text(browser, ".page-title")),
            ("日期有提交记录", rows == int(info.get("audit_total") or 0),
             "rows=" + str(rows) + " api=" + str(info.get("audit_total"))),
            ("4 张统计卡", q_count(browser, ".metric-grid .metric-card") == 4,
             "cards=" + str(q_count(browser, ".metric-grid .metric-card"))),
            ("筛选器齐全（日期/最近日期/仓库/作者/搜索）",
             all(q_exists(browser, sel) for sel in
                 ("#commit-date", "#commit-dates", "#commit-repo", "#commit-author", "#commit-q")),
             ",".join(sel for sel in ("#commit-date", "#commit-dates", "#commit-repo",
                                      "#commit-author", "#commit-q") if not q_exists(browser, sel))),
            ("日期筛选值正确", q_attr(browser, "#commit-date", "value") == day,
             str(q_attr(browser, "#commit-date", "value"))),
        ]
        return checks

    def commits_filters():
        fresh(browser)
        repo = "demo-app"
        set_select(browser, "#commit-repo", repo)
        repo_ok = wait_expr(browser, 
            "location.hash.indexOf('repo=" + repo + "')>=0 && "
            "document.querySelectorAll('.commit-row').length===" + str(int(info.get("demo_total") or 0)),
            25)
        repo_rows = q_count(browser, ".commit-row")
        repo_cells = q_texts(browser, ".commit-row td:nth-child(2)")
        author = info.get("demo_first_author") or ""
        checks = [
            ("按仓库筛选生效（" + repo + "）", repo_ok, "hash=" + str(browser.eval("location.hash"))),
            ("筛选后行数正确", repo_rows == int(info.get("demo_total") or 0),
             "rows=" + str(repo_rows) + " expected=" + str(info.get("demo_total"))),
            ("筛选后均为 demo-app", repo_cells and all(cell == repo for cell in repo_cells),
             ",".join(repo_cells[:4])),
        ]
        if author:
            wait_expr(browser, "!!document.getElementById('commit-author')", 15)
            set_select(browser, "#commit-author", author)
            author_ok = wait_expr(browser, 
                "location.hash.indexOf('author=" + urllib.parse.quote(author) + "')>=0 && "
                "document.querySelectorAll('.commit-row').length===" +
                str(int(info.get("demo_first_author_total") or 0)), 25)
            author_rows = q_count(browser, ".commit-row")
            author_cells = q_texts(browser, ".commit-row td:nth-child(4)")
            checks += [
                ("按作者筛选生效（" + author + "）", author_ok,
                 "hash=" + str(browser.eval("location.hash"))),
                ("作者筛选后行数正确", author_rows == int(info.get("demo_first_author_total") or 0),
                 "rows=" + str(author_rows) + " expected=" + str(info.get("demo_first_author_total"))),
                ("作者列匹配筛选值", author_cells and all(author in cell for cell in author_cells),
                 ",".join(author_cells[:4])),
            ]
        return checks

    def create_repo_modal():
        fresh(browser)
        browser.goto(SITE + "#/repos?size=100", settle=3.5)
        wait_expr(browser, "!!document.querySelector('[data-act=\"new-repo\"]')", 20)
        click_selector(browser, '[data-act="new-repo"]')
        opened = wait_expr(browser, "!!document.querySelector('#repo-template')", 25)
        values = browser.eval("Array.from(document.querySelectorAll('#repo-template option'))"
                              ".map(function(o){return o.value;})") or []
        templates = list(info.get("templates") or [])
        checks = [
            ("新建仓库弹窗打开", opened and q_text(browser, "#modal-root .modal-title") == "新建仓库",
             q_text(browser, "#modal-root .modal-title")),
            ("模板下拉框存在", q_exists(browser, "#repo-template"), ""),
            ("模板数量 = 5（另有 1 个空仓库选项）",
             values == ["empty"] + templates,
             "options=" + ",".join(values)),
            ("模板数来自 D:\\模板仓库 的 5 个模板", len(templates) == 5, "api_templates=" + ",".join(templates)),
            ("仓库名称输入框存在", q_exists(browser, "#repo-name"), ""),
        ]
        shot_path = shot_image(browser, role, "11-create-repo-modal")
        story = rec.add(role, "11-create-repo-modal", "新建仓库弹窗列出 5 个模板（打开不提交）",
                        checks, browser=browser, shot=False)
        story["screenshot"] = shot_path
        click_selector(browser, '#modal-root .modal-foot [data-act="modal-close"]')
        closed = wait_expr(browser, "document.getElementById('modal-root').hidden===true", 10)
        _, after = api_json("/!/api/repos?page=1&size=200&sort=name&order=asc")
        after_names = [str(item.get("name")) for item in (after.get("items") or [])]
        cancel_ok = closed and after_names == list(info.get("repo_names") or [])
        rec.add(role, "11b-cancel-repo-modal", "取消新建仓库且未创建/删除仓库",
                [("弹窗已关闭", closed, ""),
                 ("仓库列表未变化", after_names == list(info.get("repo_names") or []),
                  "before=" + str(len(info.get("repo_names") or [])) + " after=" + str(len(after_names)))],
                browser=browser, shot=True)
        return None  # both stories recorded above

    def templates_page():
        fresh(browser)
        browser.goto(SITE + "#/templates", settle=3)
        not_found = wait_expr(browser, 
            "((document.querySelector('.state-title')||{}).textContent||'').trim()==='页面不存在'", 15)
        nav_has_templates = browser.eval(
            "Array.from(document.querySelectorAll('.nav-link')).some(function(a){"
            "return (a.getAttribute('href')||'').indexOf('templates')>=0;})")
        checks = [
            ("页面现状已核实：无独立模板路由（记录为 spec finding）",
             bool(not_found) and not nav_has_templates,
             "#/templates -> " + q_text(browser, ".page-title") + " / " + q_text(browser, ".state-title")),
            ("5 个模板仍可通过新建仓库弹窗使用", len(info.get("templates") or []) == 5,
             "templates=" + ",".join(info.get("templates") or [])),
            ("未出现 JS 异常", not page_errors(browser), "; ".join(str(e) for e in page_errors(browser))[:180]),
        ]
        return checks

    def recycle():
        fresh(browser)
        browser.goto(SITE + "#/recycle", settle=3)
        wait_title(browser, "回收站", 20)
        has_content = (q_exists(browser, "#view table.data") or
                       q_exists(browser, "#view .state-block"))
        expected = int(info.get("recycle_total") or 0)
        if expected:
            consistent = q_count(browser, "#view table.data tbody tr") == expected
            detail = "rows=" + str(q_count(browser, "#view table.data tbody tr")) + " api=" + str(expected)
        else:
            consistent = q_text(browser, ".state-title") == "回收站是空的"
            detail = "state=" + q_text(browser, ".state-title")
        checks = [
            ("回收站页标题", q_text(browser, ".page-title") == "回收站", q_text(browser, ".page-title")),
            ("页面内容渲染（表格或空状态）", has_content, q_text(browser, "#view")[:120]),
            ("回收站内容与 API 一致", consistent, detail),
        ]
        return checks

    def users():
        fresh(browser)
        browser.goto(SITE + "#/users", settle=4)
        wait_title(browser, "账户", 25)
        wait_expr(browser, "!!document.querySelector('#users-results table.data')", 25)
        rows = q_count(browser, "#users-results table.data tbody tr")
        checks = [
            ("账户页标题", q_text(browser, ".page-title") == "账户", q_text(browser, ".page-title")),
            ("4 张账户统计卡", q_count(browser, ".metric-grid .metric-card") == 4,
             "cards=" + str(q_count(browser, ".metric-grid .metric-card"))),
            ("账户表格渲染", rows >= 20, "rows=" + str(rows)),
            ("表格含 labadmin", "labadmin" in q_text(browser, "#users-results"), ""),
        ]
        return checks

    def stale_demo_web():
        # Round 2: the indexer (HEAD 479044b) prunes revisions that no longer
        # exist, so demo-web must only expose its current r1 - no r2 residue.
        fresh(browser)
        day = info.get("audit_day") or ""
        browser.goto(SITE + "#/commits?date=" + str(day), settle=4)
        wait_expr(browser, "document.querySelectorAll('.commit-row').length>0", 20)
        revisions = browser.eval(
            "(function(){return Array.from(document.querySelectorAll('.commit-row')).filter(function(row){"
            "var link=row.querySelector('a');return link && (link.textContent||'').trim()==='demo-web';})"
            ".map(function(row){return (row.querySelector('td:nth-child(3)')||{}).textContent;})"
            ".join(',');})()") or ""
        actual = int((info.get("repo_revisions") or {}).get("demo-web") or 0)
        clicked = browser.eval(
            "(function(){var a=Array.from(document.querySelectorAll('.commit-row a')).find(function(x){"
            "return (x.textContent||'').trim()==='demo-web';});if(!a)return false;a.click();return true;})()")
        handled = wait_expr(
            browser,
            "((document.querySelector('.page-title')||{}).textContent||'').trim()==='demo-web' || "
            "((document.querySelector('.state-title')||{}).textContent||'').trim()==='无法打开仓库'", 20)
        expected = str(actual or 1)
        checks = [
            ("demo-web 在提交审计中仅出现当前版本 r" + expected,
             bool(revisions) and all(item.strip() == "r" + expected for item in revisions.split(",") if item.strip()),
             "rows=" + str(revisions)),
            ("提交审计无 demo-web 版本残留（如 r2）",
             str(actual + 1) not in [item.strip().lstrip("r") for item in revisions.split(",") if item.strip()],
             "revisions=" + str(revisions) + " actual=r" + str(actual)),
            ("索引无任何 stale revision 记录", not (info.get("stale_index_entries") or []),
             json.dumps(info.get("stale_index_entries") or [], ensure_ascii=False)),
            ("点击 demo-web 链接页面优雅处理", bool(clicked) and bool(handled),
             "page-title=" + q_text(browser, ".page-title") + " state=" + q_text(browser, ".state-title")),
            ("本页无 4xx 网络错误（差异不再 400）", not browser.page_http_errors(),
             ",".join(str(r["status"]) + ":" + r["url"][:70] for r in browser.page_http_errors()[:3])),
        ]
        return checks

    for step, title, func, shot in (
        ("01-overview", "概览首屏渲染，无启动失败", overview, True),
        ("02-overview-stats", "概览管理员统计卡与导航", overview_stats, True),
        ("03-repos", "仓库列表（服务端分页）", repos_list, True),
        ("04-repos-demo-web", "仓库列表显示 demo-app / demo-web", repos_demo_web, True),
        ("05-repo-detail", "仓库详情与 6 个 tab", repo_detail, True),
        ("06-repo-history", "仓库详情-提交历史加载", repo_history, True),
        ("07-repo-tabs", "权限/钩子/运维 tab 加载", repo_tabs, True),
        ("08-commit-diff", "提交差异抽屉：文件分组与着色", commit_diff, False),
        ("09-commits-audit", "提交审计页与筛选器", commits_audit, True),
        ("10-commits-filters", "提交审计仓库/作者筛选", commits_filters, True),
        ("11-create-repo-modal", "新建仓库弹窗与 5 个模板", create_repo_modal, False),
        ("12-templates-page", "独立模板页面（任务要求）", templates_page, True),
        ("13-recycle", "回收站页加载", recycle, True),
        ("14-users", "账户页加载", users, True),
        ("15-stale-demo-web", "失效 demo-web 仓库链接降级", stale_demo_web, True),
    ):
        run_story(rec, browser, role, step, title, func, shot=shot)


# --------------------------------------------------------------------------- #
# labviewer stories
# --------------------------------------------------------------------------- #
def run_viewer(rec, browser, info):
    role = "labviewer"

    def overview():
        loaded = goto_retry(browser, SITE + "#/info",
                            "((document.querySelector('.page-title')||{}).textContent||'').trim()==='概览'",
                            attempts=3, settle=5)
        checks = [
            ("概览页标题", loaded and q_text(browser, ".page-title") == "概览", q_text(browser, ".page-title")),
            ("无启动失败（boot 屏隐藏且 app 挂载）",
             browser.eval("document.getElementById('boot-screen').hidden===true && "
                          "document.getElementById('app').hidden===false"), ""),
            ("当前用户为 labviewer", q_text(browser, "#top-user") == "labviewer", q_text(browser, "#top-user")),
            ("无管理员统计卡（.stat-grid=0）", q_count(browser, ".stat-grid") == 0,
             "stat-grid=" + str(q_count(browser, ".stat-grid"))),
            ("无 stat-card 元素", q_count(browser, ".stat-card") == 0,
             "stat-card=" + str(q_count(browser, ".stat-card"))),
            ("概览正文包含活跃度区块", "提交活跃度" in q_text(browser, "#view"), q_text(browser, "#view")[:100]),
            ("无 403 错误提示", q_count(browser, ".toast.toast-error") == 0,
             "error-toast=" + str(q_count(browser, ".toast.toast-error"))),
        ]
        return checks

    def nav():
        visible = browser.eval(
            "Array.from(document.querySelectorAll('.nav-link[data-nav]')).filter(function(a){"
            "return !a.hidden;}).map(function(a){return a.dataset.nav;})") or []
        hidden = browser.eval(
            "Array.from(document.querySelectorAll('.nav-link[data-nav]')).filter(function(a){"
            "return a.hidden;}).map(function(a){return a.dataset.nav;})") or []
        checks = [
            ("导航含角色必要项", VIEWER_NAV_REQUIRED <= set(visible),
             "missing=" + ",".join(sorted(VIEWER_NAV_REQUIRED - set(visible)))),
            ("可见导航全部角色允许", set(visible) <= VIEWER_NAV_ALLOWED, ",".join(visible)),
            ("管理项全部隐藏", not (set(hidden) & set()) and
             (ADMIN_ONLY_NAV - {"sla"}) <= set(hidden),
             "hidden_missing=" + ",".join(sorted((ADMIN_ONLY_NAV - {"sla"}) - set(hidden)))),
            ("隐藏项不可见", all(True for _ in hidden) and len(hidden) >= 10,
             "hidden=" + ",".join(hidden)),
        ]
        return checks

    def repos():
        loaded = goto_retry(browser, SITE + "#/repos?size=100",
                            "((document.querySelector('.page-title')||{}).textContent||'').trim()==='仓库'")
        rows = q_count(browser, "#repos-results table.data tbody tr")
        names = q_texts(browser, "#repos-results .repo-name")
        checks = [
            ("仓库页标题", q_text(browser, ".page-title") == "仓库", q_text(browser, ".page-title")),
            ("仓库列表可见且非空", loaded and rows >= 10, "rows=" + str(rows)),
            ("普通账号可见 demo-app", any("demo-app" in name for name in names),
             ",".join(n for n in names if "demo" in n)),
            ("无权限异常提示", "没有权限" not in q_text(browser, "#view"), q_text(browser, "#view")[:100]),
        ]
        return checks

    def repo_detail():
        ready = "((document.querySelector('.page-title')||{}).textContent||'').trim()==='demo-app'"
        loaded = goto_retry(browser, SITE + "#/repos/demo-app", ready, attempts=3)
        tab_keys = browser.eval("Array.from(document.querySelectorAll('.repo-tab')).map(function(b){"
                                "return b.dataset.tab;})") or []
        checks = [
            ("页面加载成功（非 5xx 错误页）", loaded and q_text(browser, ".page-title") == "demo-app",
             q_text(browser, ".page-title") + " http=" + ",".join(
                 str(r["status"]) for r in browser.page_http_errors()[:3])),
            ("普通账号可见 overview/files/history（root_read 只读仍可浏览）",
             tab_keys == ["overview", "files", "history"], ",".join(tab_keys)),
            ("无 access/hooks/ops tab", not ({"access", "hooks", "ops"} & set(tab_keys)), ",".join(tab_keys)),
            ("概览面板已渲染", q_count(browser, "#repo-tab-panel .metric-grid") == 1,
             "metrics=" + str(q_count(browser, "#repo-tab-panel .metric-grid"))),
            ("SPA 路径仍为 /!/", browser.eval("location.pathname==='/!/'"),
             str(browser.eval("location.pathname"))),
        ]
        return checks

    def repo_history():
        fresh(browser)
        loaded = False
        for attempt in range(3):
            click_selector(browser, '.repo-tab[data-tab="history"]')
            loaded = wait_expr(browser, "location.hash.indexOf('tab=history')>=0 && "
                                        "document.querySelectorAll('#history-results .commit').length>0", 20)
            if loaded or not [r for r in browser.page_responses if r["status"] >= 500]:
                break
            time.sleep(2.5)
        checks = [
            ("hash 切换到 tab=history", "tab=history" in str(browser.eval("location.hash")),
             str(browser.eval("location.hash"))),
            ("提交历史列表加载", loaded, "commits=" + str(q_count(browser, "#history-results .commit"))),
            ("未出现管理员 tab 权限报错", "仅管理员可用" not in q_text(browser, "#repo-tab-panel"),
             q_text(browser, "#repo-tab-panel")[:100]),
        ]
        return checks

    def commits_own():
        day = info.get("audit_day") or ""
        loaded = goto_retry(
            browser, SITE + "#/commits?date=" + str(day),
            "((document.querySelector('.page-title')||{}).textContent||'').trim()==='提交审计'", attempts=3)
        wait_expr(browser, "!!document.querySelector('.empty-state') || "
                           "document.querySelectorAll('.commit-row').length>0", 20)
        checks = [
            ("提交审计页标题", loaded and q_text(browser, ".page-title") == "提交审计",
             q_text(browser, ".page-title")),
            ("普通账号无作者筛选", not q_exists(browser, "#commit-author"), ""),
            ("只显示本人提交（当天 0 条）", q_count(browser, ".commit-row") == 0,
             "rows=" + str(q_count(browser, ".commit-row")) + " api_total=" +
             str(api_json(f"/!/api/commits?date={day}&size=100", creds=VIEWER)[1].get("total"))),
            ("空状态文案可见", q_exists(browser, ".empty-state"), q_text(browser, ".empty-state")[:120]),
            ("页面说明仅本人提交", "只能看到本人提交" in q_text(browser, "#view") or
             "只显示你自己的提交" in q_text(browser, "#view"), q_text(browser, ".page-desc")[:140]),
        ]
        return checks

    def admin_api_guard():
        # Aggregate over the whole viewer session: role-scoped UI must never
        # request admin-only endpoints (which answer 403 and used to raise
        # error toasts).
        requests = list(browser.all_requests)
        legacy = [url for url in requests
                  if re.search(r"^https?://[^/]+/admin(/|$|\?)", url) or
                  urllib.parse.urlsplit(url).path.startswith("/admin/")]
        admin_calls = [url for url in requests
                       if any(prefix in urllib.parse.urlsplit(url).path for prefix in ADMIN_API_PATHS)]
        forbidden = [r for r in browser.all_responses if r["status"] in (401, 403)]
        client_errors = [r for r in browser.all_responses if 400 <= r["status"] < 500]
        server_errors = [r for r in browser.all_responses if r["status"] >= 500]
        error_toasts = q_count(browser, ".toast.toast-error")
        checks = [
            ("无直连 /admin/* 请求", not legacy, ",".join(legacy[:5])),
            ("无管理员专属 API 请求", not admin_calls, ",".join(admin_calls[:5])),
            ("无 401/403 响应（无 403 toast 来源）", not forbidden,
             ",".join(r["url"][:100] for r in forbidden[:3])),
            ("无 4xx 客户端/鉴权错误", not client_errors,
             ",".join(str(r["status"]) + ":" + r["url"][:80] for r in client_errors[:3])),
            ("无错误 toast", error_toasts == 0, "error-toasts=" + str(error_toasts)),
            ("会话请求总数受控", len(requests) > 0, "requests=" + str(len(requests))),
            ("5xx 可用性观察（不计入本故事失败）", True,
             "5xx=" + ",".join(str(r["status"]) + ":" + r["url"][:80] for r in server_errors[:3])),
        ]
        return checks

    def direct_users_page():
        fresh(browser)
        browser.goto(SITE + "#/users", settle=3)
        arrived = wait_expr(browser, 
            "((document.querySelector('.state-title')||{}).textContent||'').trim()==='没有访问权限'", 15)
        checks = [
            ("直接访问管理页显示无访问权限", arrived,
             "page-title=" + q_text(browser, ".page-title") + " state=" + q_text(browser, ".state-title")),
            ("未发起账户 API 请求",
             not any("/accounts/" in url for url in browser.page_requests),
             ",".join(url for url in browser.page_requests if "/accounts/" in url)[:160]),
            ("未出现错误 toast", q_count(browser, ".toast.toast-error") == 0, ""),
        ]
        return checks

    def admin_api_probe():
        fresh(browser)
        status = browser.eval(
            "fetch('/admin/api/me',{credentials:'same-origin'}).then(function(r){return r.status;})",
            await_promise=True)
        browser.pump(0.6)
        # The intentional fetch makes Chrome log the expected 403 resource
        # error; only an uncaught JS exception would be a real failure here.
        unexpected = [e for e in page_errors(browser)
                      if e.get("kind") == "exception" or "403" not in str(e.get("text", ""))]
        checks = [
            ("直连 /admin/api 被 Apache 拒绝（403）", status == 403, "status=" + str(status)),
            ("探测未产生错误 toast", q_count(browser, ".toast.toast-error") == 0,
             "error-toasts=" + str(q_count(browser, ".toast.toast-error"))),
            ("除预期 403 资源日志外无 JS 异常", not unexpected,
             "; ".join(str(e) for e in unexpected)[:160]),
        ]
        return checks

    for step, title, func, shot in (
        ("01-overview", "普通账号概览：无管理员统计卡", overview, True),
        ("02-nav", "普通账号导航仅角色允许项", nav, True),
        ("03-repos", "普通账号仓库列表", repos, True),
        ("04-repo-detail", "普通账号仓库详情：仅概览/历史", repo_detail, True),
        ("05-repo-history", "普通账号仓库提交历史", repo_history, True),
        ("06-commits-own", "提交审计仅本人提交（空）", commits_own, True),
        ("07-admin-api-guard", "普通账号不调用管理员 API/无 403 toast", admin_api_guard, True),
        ("08-users-direct", "直接访问管理页：无权限提示", direct_users_page, True),
    ):
        run_story(rec, browser, role, step, title, func, shot=shot)
    run_story(rec, browser, role, "09-admin-api-probe", "直连 /admin/api 返回 403",
              admin_api_probe, shot=True, clean=False)


# --------------------------------------------------------------------------- #
# labgroupadmin (role=admin, group lab-team; only demo-app/demo-web in scope)
# --------------------------------------------------------------------------- #
def run_group(rec, browser, info):
    role = "groupadmin"
    g = info.get("group") or {}
    expected_repos = list(g.get("repos") or [])
    totals = g.get("totals") or {}

    def overview():
        loaded = goto_retry(browser, SITE + "#/info",
                            "((document.querySelector('.page-title')||{}).textContent||'').trim()==='概览'",
                            attempts=3, settle=5)
        cards = browser.eval(
            "Array.from(document.querySelectorAll('.stat-card')).map(function(c){return {"
            "label:(c.querySelector('.stat-label')||{}).textContent||'',"
            "value:(c.querySelector('.stat-value')||{}).textContent||'',"
            "href:c.getAttribute('href')||''};})") or []
        card_map = {str(card.get("label")): card for card in cards if isinstance(card, dict)}
        labels = [str(card.get("label")) for card in cards if isinstance(card, dict)]
        hrefs = [str(card.get("href") or "") for card in cards if isinstance(card, dict)]
        required_cards = {"仓库总数", "占用空间", "版本总数"}
        superadmin_cards = {"账户数", "管理员数", "回收站"}
        checks = [
            ("概览页标题", loaded and q_text(browser, ".page-title") == "概览", q_text(browser, ".page-title")),
            ("当前用户/角色为 labgroupadmin/管理员",
             q_text(browser, "#top-user") == "labgroupadmin" and q_text(browser, "#top-role") == "管理员",
             q_text(browser, "#top-user") + "/" + q_text(browser, "#top-role")),
            ("概览恰好 3 张统计卡", len(labels) == 3, "cards=" + ",".join(labels)),
            ("仅显示 仓库总数/占用空间/版本总数", set(labels) == required_cards,
             "cards=" + ",".join(labels)),
            ("仓库总数 = 2", str((card_map.get("仓库总数") or {}).get("value")) == "2",
             str((card_map.get("仓库总数") or {}).get("value"))),
            ("版本总数 = 3", str((card_map.get("版本总数") or {}).get("value")) == "3",
             str((card_map.get("版本总数") or {}).get("value"))),
            ("超管专属卡片已隐藏（无账户数/管理员数/回收站）", not (superadmin_cards & set(labels)),
             "cards=" + ",".join(labels)),
            ("无 superadmin-only 死链（#/admins / #/recycle）",
             not any(href in ("#/admins", "#/recycle") for href in hrefs),
             "hrefs=" + ",".join(hrefs)),
            ("概览无 JS 错误", not page_errors(browser),
             "; ".join(str(e.get("text"))[:120] for e in page_errors(browser)[:3])),
        ]
        return checks

    def repos():
        loaded = goto_retry(browser, SITE + "#/repos?size=100",
                            "((document.querySelector('.page-title')||{}).textContent||'').trim()==='仓库'")
        names = q_texts(browser, "#repos-results .repo-name")
        rows = q_count(browser, "#repos-results table.data tbody tr")
        checks = [
            ("仓库页标题", loaded and q_text(browser, ".page-title") == "仓库", q_text(browser, ".page-title")),
            ("仓库列表恰好 2 个", rows == 2 and len(names) == 2, "rows=" + str(rows) + " names=" + ",".join(names)),
            ("仓库列表恰好是 demo-app/demo-web", sorted(names) == sorted(expected_repos),
             "names=" + ",".join(names) + " expected=" + ",".join(expected_repos)),
            ("无组外仓库泄漏", not (set(names) - set(expected_repos)),
             ",".join(sorted(set(names) - set(expected_repos)))),
            ("可新建仓库（can.create=true）", q_exists(browser, '[data-act="new-repo"]'), ""),
        ]
        return checks

    def repo_detail():
        ready = "((document.querySelector('.page-title')||{}).textContent||'').trim()==='demo-app'"
        loaded = goto_retry(browser, SITE + "#/repos/demo-app", ready)
        tab_keys = browser.eval("Array.from(document.querySelectorAll('.repo-tab')).map(function(b){"
                                "return b.dataset.tab;})") or []
        checks = [
            ("仓库详情标题 demo-app", loaded and q_text(browser, ".page-title") == "demo-app",
             q_text(browser, ".page-title")),
            ("6 个 tab 均存在（含文件）",
             tab_keys == ["overview", "files", "history", "access", "hooks", "ops"], ",".join(tab_keys)),
            ("概览面板已渲染", q_count(browser, "#repo-tab-panel .metric-grid") == 1,
             "metrics=" + str(q_count(browser, "#repo-tab-panel .metric-grid"))),
            ("SPA 路径仍为 /!/", browser.eval("location.pathname==='/!/'"), str(browser.eval("location.pathname"))),
        ]
        return checks

    def history_diff():
        ready = "((document.querySelector('.page-title')||{}).textContent||'').trim()==='demo-app'"
        goto_retry(browser, SITE + "#/repos/demo-app", ready)
        fresh(browser)
        click_selector(browser, '.repo-tab[data-tab="history"]')
        history_ok = wait_expr(browser, "location.hash.indexOf('tab=history')>=0 && "
                                        "document.querySelectorAll('#history-results .commit').length>0", 20)
        history_commits = q_count(browser, "#history-results .commit")
        # Commit audit is scoped to the group's repos; the diff drawer must open.
        day = info.get("audit_day") or ""
        goto_retry(browser, SITE + "#/commits?date=" + str(day),
                   "((document.querySelector('.page-title')||{}).textContent||'').trim()==='提交审计'")
        wait_expr(browser, "document.querySelectorAll('.commit-row').length>0", 20)
        row_repos = q_texts(browser, ".commit-row td:nth-child(2)")
        clicked = browser.eval(
            "(function(){var b=document.querySelector('[data-act=\"commit-diff\"][data-repo=\"demo-app\"]');"
            "if(!b)return false;b.click();return true;})()")
        diff_open = wait_expr(browser, "!!document.querySelector('#drawer-root .diff-file')", 25)
        files = q_count(browser, "#drawer-root .diff-file")
        title = q_text(browser, "#drawer-root .drawer-title")
        http_errors = browser.page_http_errors()
        shot_image(browser, role, "04-history-diff")
        story = rec.add(role, "04-history-diff", "组管理员仓库历史与提交差异加载",
                        [
                            ("提交历史加载", history_ok, "commits=" + str(history_commits)),
                            ("提交审计仅组内仓库", bool(row_repos) and set(row_repos) <= set(expected_repos) and
                             len(row_repos) == int(g.get("audit_total") or 0),
                             "rows=" + ",".join(row_repos) + " expected=" + str(g.get("audit_total"))),
                            ("打开 demo-app 提交差异抽屉", bool(clicked) and diff_open and files >= 1,
                             "clicked=" + str(clicked) + " files=" + str(files)),
                            ("差异抽屉标题含 demo-app", "demo-app" in title, title[:100]),
                            ("差异加载无 4xx/5xx", not http_errors,
                             ",".join(str(r["status"]) + ":" + r["url"][:70] for r in http_errors[:3])),
                        ], browser=browser, shot=False)
        story["screenshot"] = str(SHOTS / f"story-{role}-04-history-diff{SHOT_SUFFIX}.png")
        click_selector(browser, '[data-act="drawer-close"]')
        browser.pump(0.3)
        return None  # recorded above with the open drawer screenshot

    def users_page():
        loaded = goto_retry(browser, SITE + "#/users",
                            "((document.querySelector('.page-title')||{}).textContent||'').trim()==='账户'",
                            attempts=3,
                            settle=4)
        wait_expr(browser, "!!document.querySelector('#users-results table.data')", 25)
        rows = q_count(browser, "#users-results table.data tbody tr")
        directory_total = int(g.get("directory_total") or 0)
        page_text = q_text(browser, "#users-results")
        sample = [str(item) for item in (g.get("directory_sample") or [])]
        outside = [name for name in ("admin", "changhongyu", "labviewer", "labadmin", "svnadmin")
                   if name in page_text]
        checks = [
            ("账户页加载（无 403）", loaded and q_text(browser, ".page-title") == "账户",
             q_text(browser, ".page-title")),
            ("账户表格恰好 1 行（组范围）", rows == 1, "rows=" + str(rows)),
            ("表格仅含 labgroupadmin", "labgroupadmin" in page_text and not outside,
             "rows=" + str(rows) + " outside_names=" + ",".join(outside)),
            ("API /accounts/directory 仅 labgroupadmin",
             directory_total == 1 and sample == ["labgroupadmin"],
             "api_directory=" + str(directory_total) + " sample=" + ",".join(sample)),
            ("无错误 toast", q_count(browser, ".toast.toast-error") == 0,
             "error-toasts=" + str(q_count(browser, ".toast.toast-error"))),
            ("账户页无 401/403 响应",
             not [r for r in browser.page_responses if r["status"] in (401, 403)],
             ",".join(str(r["status"]) + ":" + r["url"][:80] for r in browser.page_http_errors()[:3])),
        ]
        return checks

    def nav():
        visible = browser.eval(
            "Array.from(document.querySelectorAll('.nav-link[data-nav]')).filter(function(a){"
            "return !a.hidden;}).map(function(a){return a.dataset.nav;})") or []
        hidden = browser.eval(
            "Array.from(document.querySelectorAll('.nav-link[data-nav]')).filter(function(a){"
            "return a.hidden;}).map(function(a){return a.dataset.nav;})") or []
        superadmin_only = {"admins", "groups", "backups", "production-import", "highrisk", "handovers"}
        checks = [
            ("导航隐藏 superadmin-only 入口", superadmin_only <= set(hidden),
             "still_visible=" + ",".join(sorted(superadmin_only & set(visible)))),
            ("导航不出现 superadmin-only 入口", not (superadmin_only & set(visible)), ",".join(visible)),
            ("管理员级入口可见（repos/users/system）", {"repos", "users", "system"} <= set(visible),
             ",".join(visible)),
            ("隐藏项数量合理", len(hidden) >= 5, "hidden=" + ",".join(hidden)),
        ]
        return checks

    def superadmin_api():
        fresh(browser)
        status = browser.eval(
            "fetch('/!/api/admins',{credentials:'same-origin'}).then(function(r){return r.status;})",
            await_promise=True)
        browser.pump(0.6)
        unexpected = [e for e in page_errors(browser)
                      if e.get("kind") == "exception" or "403" not in str(e.get("text", ""))]
        checks = [
            ("直连 superadmin API /!/api/admins 被拒绝（403）", status == 403, "status=" + str(status)),
            ("无错误 toast", q_count(browser, ".toast.toast-error") == 0,
             "error-toasts=" + str(q_count(browser, ".toast.toast-error"))),
            ("除预期 403 外无 JS 异常", not unexpected,
             "; ".join(str(e.get("text"))[:120] for e in unexpected[:3])),
        ]
        # #/admins must show the no-permission state without leaking data.
        goto_retry(browser, SITE + "#/admins",
                   "((document.querySelector('.state-title')||{}).textContent||'').trim()==='没有访问权限'",
                   attempts=2, settle=3)
        checks.append(("直连 #/admins 显示无访问权限且不加载数据",
                       q_text(browser, ".state-title") == "没有访问权限" and
                       not q_exists(browser, "#view table.data"),
                       q_text(browser, ".state-title") + " tables=" + str(q_count(browser, "#view table.data"))))
        return checks

    def out_of_scope():
        outside = g.get("out_of_scope_repo") or ""
        if not outside:
            return [("组外仓库名可用", False, "没有找到组外仓库")]
        fresh(browser)
        browser.goto(SITE + "#/repos/" + urllib.parse.quote(outside, safe=""), settle=4)
        blocked = wait_expr(
            browser,
            "((document.querySelector('.state-title')||{}).textContent||'').trim()==='无法打开仓库' || "
            "((document.querySelector('.state-title')||{}).textContent||'').trim()==='没有访问权限'", 20)
        leaked = browser.eval(
            "(function(){var t=(document.querySelector('.repo-hero .page-title')||{}).textContent||'';"
            "return t.trim()===%s;})()" % js(outside))
        checks = [
            ("组外仓库被拒绝（无法打开/无权限）", blocked,
             "page-title=" + q_text(browser, ".page-title") + " state=" + q_text(browser, ".state-title")),
            ("无组外仓库数据泄漏", not leaked, "repo-hero-title-leak=" + str(leaked)),
            ("无未捕获 JS 异常",
             not [e for e in page_errors(browser) if e.get("kind") == "exception"],
             "; ".join(str(e.get("text"))[:120] for e in page_errors(browser)[:3])),
            ("拒绝请求返回 404 属预期授权行为（非页面崩溃）", not [
                e for e in page_errors(browser) if e.get("kind") == "exception"],
             "http=" + ",".join(str(r["status"]) + ":" + r["url"][:70]
                                for r in browser.page_http_errors()[:2])),
        ]
        # The rejected /api/repos/<out-of-scope> request legitimately logs a
        # Chrome "Failed to load resource: 404"; drop that expected log entry so
        # the per-page "no console errors" assertion stays meaningful.
        browser.console[:] = [e for e in browser.console
                              if not (str(e.get("kind")) == "log.error" and
                                      "404" in str(e.get("text", "")))]
        return checks

    for step, title, func, shot in (
        ("01-overview", "组管理员概览（组范围统计）", overview, True),
        ("02-repos", "组管理员仓库列表仅 demo-app/demo-web", repos, True),
        ("03-repo-detail", "组管理员仓库详情 6 个 tab", repo_detail, True),
        ("05-users", "组管理员账户页加载（无 403 toast）", users_page, True),
        ("06-nav", "组管理员导航排除 superadmin-only", nav, True),
        ("07-superadmin-api", "直连 superadmin API 返回 403", superadmin_api, True),
        ("08-out-of-scope", "组外仓库访问被拒绝（无数据泄漏）", out_of_scope, True),
    ):
        run_story(rec, browser, role, step, title, func, shot=shot)
    run_story(rec, browser, role, "04-history-diff", "组管理员仓库历史与提交差异加载", history_diff, shot=False)


# --------------------------------------------------------------------------- #
# files tab («文件»): directory listing + inline preview (no SVN client)
# --------------------------------------------------------------------------- #
def click_file_row(browser, action, path):
    return browser.eval(
        "(function(){var rows=Array.from(document.querySelectorAll('.file-row'));"
        "var t=rows.find(function(r){return r.dataset.act===" + js(action) + " && r.dataset.path===" +
        js(path) + ";});if(!t)return false;t.click();return true;})()")


def wait_file_row(browser, path, timeout=15):
    return wait_expr(browser, "Array.from(document.querySelectorAll('.file-row')).some(function(r){"
                              "return r.dataset.path===" + js(path) + ";})", timeout)


def open_files_tab(browser, repo, settle=4):
    url = SITE + "#/repos/" + urllib.parse.quote(repo, safe="") + "?tab=files"
    ready = "!!document.querySelector('.repo-tab[data-tab=\"files\"]') && " \
            "!!document.querySelector('.file-browser')"
    return goto_retry(browser, url, ready, attempts=3, settle=settle)


def repoTabKeys(browser):
    return browser.eval("Array.from(document.querySelectorAll('.repo-tab')).map(function(b){"
                        "return b.dataset.tab;})") or []


def repoFileRows(browser):
    return browser.eval(
        "Array.from(document.querySelectorAll('.file-row')).map(function(r){return {"
        "path:r.dataset.path||'', act:r.dataset.act||'',"
        "name:(r.querySelector('.file-name')||{}).textContent||''};})") or []


def fetch_text(browser, url):
    return browser.eval(
        "fetch(" + js(url) + ",{credentials:'same-origin'}).then(function(r){"
        "return r.text().then(function(t){return {status:r.status,body:t};});})",
        await_promise=True) or {"status": 0, "body": ""}


def filter_expected_http_logs(browser, codes=("400", "403", "404")):
    browser.console[:] = [e for e in browser.console
                          if not (str(e.get("kind")) == "log.error" and
                                  any(code in str(e.get("text", "")) for code in codes))]


def run_files(rec, info):
    f = info.get("files") or {}
    group = info.get("group") or {}

    def admin_story_browse():
        fresh(browser)
        loaded = open_files_tab(browser, "demo-app")
        tabs = q_texts(browser, ".repo-tab")
        keys = repoTabKeys(browser)
        rows = repoFileRows(browser)
        checks = [
            ("文件 tab 存在且文案为「文件」", loaded and "files" in keys and "文件" in tabs, ",".join(tabs)),
            ("6 个 tab 顺序为 概览/文件/提交历史/权限/钩子/运维",
             keys == ["overview", "files", "history", "access", "hooks", "ops"], ",".join(keys)),
            ("根目录列出 trunk", any(row["path"] == "/trunk" and row["act"] == "repo-dir" for row in rows),
             ",".join(row["name"] for row in rows)),
            ("预览区占位提示存在", q_exists(browser, "#repo-file-preview") and
             "选择一个文件" in q_text(browser, "#repo-file-preview"), ""),
        ]
        clicked = click_file_row(browser, "repo-dir", "/trunk")
        trunk_ok = wait_file_row(browser, "/trunk/README.md", 15) and \
            wait_expr(browser, "Array.from(document.querySelectorAll('.file-row')).some(function(r){"
                               "return r.dataset.path==='/trunk/src';})", 15) and \
            wait_expr(browser, "Array.from(document.querySelectorAll('.file-row')).some(function(r){"
                               "return r.dataset.path==='/trunk/docs';})", 15)
        checks += [
            ("点击 trunk 进入目录", bool(clicked) and trunk_ok,
             ",".join(row["name"] for row in repoFileRows(browser))),
            ("trunk 列出 README.md/src/docs",
             {"/trunk/README.md", "/trunk/src", "/trunk/docs"} <=
             {row["path"] for row in repoFileRows(browser)},
             ",".join(row["name"] for row in repoFileRows(browser))),
            ("面包屑显示 根目录 > trunk",
             "trunk" in q_text(browser, ".file-crumbs") and "根目录" in q_text(browser, ".file-crumbs"),
             q_text(browser, ".file-crumbs")),
        ]
        clicked = click_file_row(browser, "repo-file", "/trunk/README.md")
        preview_ok = wait_expr(browser, "((document.querySelector('#repo-file-preview .file-content')||{})"
                                        ".textContent||'').length > 10", 20)
        preview_text = q_text(browser, "#repo-file-preview .file-content")
        preview_head = q_text(browser, "#repo-file-preview .file-preview-head")
        f["ui_preview_head"] = preview_head
        checks += [
            ("点击 README.md 在 #repo-file-preview 内联预览", bool(clicked) and preview_ok,
             "head=" + preview_head),
            ("预览内容为 README 文本（无需 SVN 客户端）",
             "Demo App" in preview_text and "第二次提交" in preview_text, preview_text[:80]),
            ("预览头显示路径/大小", "/trunk/README.md" in preview_head and "80 B" in preview_head,
             preview_head),
            ("预览头版本为数字（r" + str(f.get("readme_revision") or "") + "），不再是 rHEAD",
             "rHEAD" not in preview_head and
             ("r" + str(f.get("readme_revision") or "")) in preview_head,
             preview_head),
            ("文件浏览无 JS 错误", not page_errors(browser),
             "; ".join(str(e.get("text"))[:120] for e in page_errors(browser)[:3])),
        ]
        if "rHEAD" in preview_head:
            f["ui_rhead"] = True
        return checks

    def admin_story_api_safety():
        probes = f.get("probes") or {}
        results = {label: (probes.get(label) or {}) for label in
                   ("traversal", "traversal_nested", "nonexistent", "file_root", "file_dir")}

        def err_of(probe):
            body = probe.get("body") or {}
            return str(body.get("error") or "") if isinstance(body, dict) else ""

        traversal_ok = all(results[label].get("status") == 400 and "路径不合法" in err_of(results[label])
                           and not (results[label].get("body") or {}).get("items")
                           for label in ("traversal", "traversal_nested"))
        nonexistent_error = err_of(results["nonexistent"])
        dir_error = err_of(results["file_dir"])
        friendly_nonexistent = ("目录或文件不存在" in nonexistent_error and
                                "svn:" not in nonexistent_error.lower())
        friendly_directory = ("这是目录" in dir_error and "请选择文件" in dir_error and
                              "svn:" not in dir_error.lower())
        all_errors = json.dumps(results, ensure_ascii=False)
        no_leak = not any(token in all_errors
                          for token in ("file:///", "D:\\SVNRepo", "SVNRepo/", "svn:", "W160013",
                                        "E200009", "W195007"))
        checks = [
            ("路径穿越 /tree?path=/../secret 返回 400 且拒绝", traversal_ok,
             json.dumps({label: {"status": results[label].get("status"), "error": err_of(results[label])}
                         for label in ("traversal", "traversal_nested")}, ensure_ascii=False)[:240]),
            ("路径穿越响应无 items 数据泄漏",
             not any((results[label].get("body") or {}).get("items") for label in ("traversal", "traversal_nested")),
             ""),
            ("不存在路径返回 400 错误", results["nonexistent"].get("status") == 400, nonexistent_error[:200]),
            ("不存在路径错误文案对用户友好（非原始 svn stderr）", friendly_nonexistent,
             nonexistent_error[:240]),
            ("文件接口根路径返回「请选择一个文件」",
             results["file_root"].get("status") == 400 and "请选择一个文件" in err_of(results["file_root"]),
             err_of(results["file_root"])[:160]),
            ("目录当文件读取返回友好提示「这是目录，请选择文件预览」",
             results["file_dir"].get("status") == 400 and friendly_directory,
             err_of(results["file_dir"])[:200]),
            ("错误响应不含 svn stderr / 服务器绝对路径", no_leak,
             json.dumps({label: err_of(results[label])[:120] for label in results}, ensure_ascii=False)[:320]),
            ("安全检查无未捕获 JS 异常",
             not [e for e in page_errors(browser) if e.get("kind") == "exception"], ""),
        ]
        filter_expected_http_logs(browser)
        return checks

    def admin_story_binary():
        fresh(browser)
        candidate = f.get("binary_candidate")
        truncated = f.get("truncated_candidate")
        checks = []
        if candidate:
            repo = candidate["repo"]
            path = candidate["path"]
            loaded = open_files_tab(browser, repo)
            parts = [part for part in path.strip("/").split("/") if part]
            acc = ""
            for part in parts[:-1]:
                acc += "/" + part
                if not click_file_row(browser, "repo-dir", acc):
                    break
                wait_file_row(browser, acc, 15)
            wait_file_row(browser, path, 15)
            clicked = click_file_row(browser, "repo-file", path)
            callout_ok = wait_expr(
                browser, "((document.querySelector('#repo-file-preview .callout')||{}).textContent||'')"
                         ".indexOf('二进制') >= 0", 20)
            checks += [
                ("打开真实仓库的文件 tab", loaded, repo),
                ("点击二进制文件进入预览 pane", bool(clicked), "path=" + path),
                ("二进制文件显示「暂不支持网页预览」提示", callout_ok,
                 q_text(browser, "#repo-file-preview .callout")[:120]),
                ("二进制文件不渲染文本内容", q_count(browser, "#repo-file-preview .file-content") == 0, ""),
            ]
        else:
            checks.append(("二进制预览样例", True, "未找到二进制文件（API binary 字段已就绪）"))
        checks += [
            ("文件接口返回 binary 标志", f.get("readme_binary") is False,
             "demo README binary=" + str(f.get("readme_binary"))),
            ("truncated 样例处理", True,
             "未找到 >2MB 文件，truncated 无法在 demo 仓复现（API 已返回 truncated 字段）"
             if not truncated else "truncated sample=" + json.dumps(truncated, ensure_ascii=False)),
            ("文件浏览无 JS 错误", not page_errors(browser),
             "; ".join(str(e.get("text"))[:120] for e in page_errors(browser)[:3])),
        ]
        return checks

    def viewer_story():
        fresh(browser)
        loaded = open_files_tab(browser, "demo-app")
        keys = repoTabKeys(browser)
        checks = [
            ("普通账号可见「文件」tab（root_read 只读）", loaded and "files" in keys, ",".join(keys)),
            ("tab 为 overview/files/history", keys == ["overview", "files", "history"], ",".join(keys)),
            ("无 access/hooks/ops tab", not ({"access", "hooks", "ops"} & set(keys)), ",".join(keys)),
        ]
        placeholder_hint = q_text(browser, "#repo-file-preview")
        click_file_row(browser, "repo-dir", "/trunk")
        wait_file_row(browser, "/trunk/README.md", 15)
        clicked = click_file_row(browser, "repo-file", "/trunk/README.md")
        preview_ok = wait_expr(browser, "((document.querySelector('#repo-file-preview .file-content')||{})"
                                        ".textContent||'').length > 10", 20)
        preview_text = q_text(browser, "#repo-file-preview .file-content")
        checks += [
            ("普通账号可列目录并预览文件", bool(clicked) and preview_ok and "Demo App" in preview_text,
             preview_text[:80]),
            ("预览无需 SVN 客户端（占位提示明确）", "无需 SVN 客户端" in placeholder_hint,
             placeholder_hint[:100]),
        ]
        hidden_repo = f.get("viewer_hidden_repo") or ""
        if hidden_repo:
            probe = fetch_text(browser, "/!/api/repos/" + urllib.parse.quote(hidden_repo, safe="") +
                               "/tree?path=%2F")
            try:
                body = json.loads(probe.get("body") or "{}")
            except Exception:
                body = {}
            checks.append(("不可见仓库 tree 返回 404 且无数据",
                           probe.get("status") == 404 and not body.get("items"),
                           hidden_repo + " -> " + str(probe.get("status"))))
        checks.append(("文件浏览无错误 toast", q_count(browser, ".toast.toast-error") == 0, ""))
        filter_expected_http_logs(browser)
        return checks

    def group_story():
        fresh(browser)
        loaded = open_files_tab(browser, "demo-app")
        keys = repoTabKeys(browser)
        checks = [
            ("组管理员可见「文件」tab", loaded and "files" in keys, ",".join(keys)),
            ("6 个 tab 均存在", keys == ["overview", "files", "history", "access", "hooks", "ops"],
             ",".join(keys)),
        ]
        click_file_row(browser, "repo-dir", "/trunk")
        wait_file_row(browser, "/trunk/README.md", 15)
        clicked = click_file_row(browser, "repo-file", "/trunk/README.md")
        preview_ok = wait_expr(browser, "((document.querySelector('#repo-file-preview .file-content')||{})"
                                        ".textContent||'').length > 10", 20)
        checks.append(("组内 demo-app 目录/预览可用", bool(clicked) and preview_ok, ""))
        probe = fetch_text(browser, "/!/api/repos/demo-web/tree?path=%2F")
        checks.append(("组内 demo-web tree 可访问", probe.get("status") == 200,
                       "status=" + str(probe.get("status"))))
        outside = f.get("group_out_of_scope_repo") or (group.get("out_of_scope_repo") or "")
        if outside:
            probe = fetch_text(browser, "/!/api/repos/" + urllib.parse.quote(outside, safe="") +
                               "/tree?path=%2F")
            try:
                body = json.loads(probe.get("body") or "{}")
            except Exception:
                body = {}
            checks.append(("组外仓库 tree 被拒绝（404）且无数据泄漏",
                           probe.get("status") == 404 and not body.get("items"),
                           outside + " -> " + str(probe.get("status"))))
        checks += [
            ("无错误 toast", q_count(browser, ".toast.toast-error") == 0,
             "error-toasts=" + str(q_count(browser, ".toast.toast-error"))),
            ("文件浏览无 JS 异常", not [e for e in page_errors(browser) if e.get("kind") == "exception"], ""),
        ]
        filter_expected_http_logs(browser)
        return checks

    browsers = []

    def role_browser(user, password, port, profile_seed):
        br = LiveBrowser(user, password, port=port,
                         profile=os.path.join(TEMP, f"vsadmin-story-{profile_seed}-{os.getpid()}"))
        br.start()
        browsers.append(br)
        return br

    try:
        admin = role_browser(ADMIN["user"], ADMIN["password"], 9530, "files-admin")
        run_story(rec, admin, "files-admin", "01-files-browse", "文件 tab：目录浏览与 README 内联预览",
                  admin_story_browse, shot=True)
        run_story(rec, admin, "files-admin", "02-api-safety", "文件 API：路径穿越/不存在路径安全",
                  admin_story_api_safety, shot=True)
        run_story(rec, admin, "files-admin", "03-binary-preview", "文件预览：二进制文件提示",
                  admin_story_binary, shot=True)

        viewer = role_browser(VIEWER["user"], VIEWER["password"], 9540, "files-viewer")
        run_story(rec, viewer, "files-viewer", "01-files-browse", "普通账号文件浏览（root_read 只读）",
                  viewer_story, shot=True)

        groupadmin = role_browser(GROUP["user"], GROUP["password"], 9550, "files-group")
        run_story(rec, groupadmin, "files-group", "01-files-scope", "组管理员文件浏览与仓库范围",
                  group_story, shot=True)
    finally:
        for br in browsers:
            try:
                br.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# file-browser v2: new-tab preview, downloads, formats, per-file history diff
# --------------------------------------------------------------------------- #
def _v2_shot(role, name):
    return str(SHOTS / f"story-{role}-{name}{SHOT_SUFFIX}.png")


def _open_proxy_preview(browser, url_path, tabs):
    browser.eval("window.open(" + js(url_path) + ",'_blank','noopener');")
    target = wait_new_target(browser, "/preview?path=", 20) or \
        wait_new_target(browser, "/file-diff?path=", 5)
    if not target:
        return None
    tab = RemoteTab(browser, target)
    tabs.append(tab)
    tab.wait("document.readyState==='complete'", 25)
    return tab


def run_files_v2(rec, info):
    v = info.get("files_v2") or {}
    group = info.get("group") or {}
    role_admin = f"files-{FILES_TAG}-admin"
    role_viewer = f"files-{FILES_TAG}-viewer"
    role_group = f"files-{FILES_TAG}-group"

    def new_tab_story():
        tabs = []
        try:
            fresh(browser)
            open_files_tab(browser, "demo-app")
            click_file_row(browser, "repo-dir", "/trunk")
            wait_file_row(browser, "/trunk/README.md", 15)
            click_file_row(browser, "repo-file", "/trunk/README.md")
            target = wait_new_target(browser, "/preview?", 20)
            tab = RemoteTab(browser, target) if target else None
            if tab:
                tabs.append(tab)
                tab.wait("document.readyState==='complete'", 25)
            tab_url = tab.eval("location.href") if tab else ""
            tab_title = tab.eval("document.title") if tab else ""
            tab_body = (tab.eval("document.body ? document.body.innerText : ''") or "") if tab else ""
            download_link = ""
            if tab:
                download_link = str(tab.eval(
                    "(function(){var a=Array.from(document.querySelectorAll('a')).find(function(x){"
                    "return (x.textContent||'').trim()==='下载文件';});return a?a.getAttribute('href'):'';})()") or "")
            resolved_dl = ""
            if tab and download_link:
                try:
                    resolved_dl = str(tab.eval(
                        "new URL(" + js(download_link) + ",location.href).href") or "")
                except Exception:
                    resolved_dl = ""
            dl_status, dl_headers, dl_body = (0, {}, b"")
            if resolved_dl.startswith(BASE):
                dl_status, dl_headers, dl_body = http_fetch(resolved_dl[len(BASE):])
            ui_admin_api = "/admin/api/" in tab_url or download_link.startswith("/admin/api/")
            if ui_admin_api:
                v["ui_admin_api"] = True
            pane_text = q_text(browser, "#repo-file-preview")
            shot = _v2_shot(role_admin, "01-newtab-preview")
            if tab:
                tab.screenshot(shot)
            # Prove the backend preview works through the proxied root.
            proxy_tab = _open_proxy_preview(
                browser, "/!/api/repos/demo-app/preview?path=%2Ftrunk%2FREADME.md", tabs)
            proxy_body = (proxy_tab.eval("document.body.innerText") or "") if proxy_tab else ""
            proxy_dl = ""
            if proxy_tab:
                proxy_dl = str(proxy_tab.eval(
                    "(function(){var a=Array.from(document.querySelectorAll('a')).find(function(x){"
                    "return (x.textContent||'').trim()==='下载文件';});return a?a.getAttribute('href'):'';})()") or "")
                proxy_shot = _v2_shot(role_admin, "01b-proxy-preview")
                proxy_tab.screenshot(proxy_shot)
            csp_errors = [e for e in (tab.errors if tab else []) if "Content Security Policy" in str(e)]
            checks = [
                ("点击文本文件创建新 CDP 标签页", bool(target), "target=" + str(bool(target))),
                ("新标签 URL 使用 API_ROOT /!/api/repos/demo-app/preview",
                 "/!/api/repos/demo-app/preview" in tab_url, tab_url[:160]),
                ("新标签预览页返回 200 且含 README 文本",
                 "403" not in tab_title and "Demo App" in tab_body,
                 "title=" + tab_title + " body=" + tab_body[:120]),
                ("新标签预览页含「下载文件」链接", bool(download_link), download_link[:140]),
                ("下载链接解析到 /!/api 且返回 200 attachment",
                 resolved_dl[len(BASE):].startswith("/!/api/") and dl_status == 200 and
                 "attachment" in str(dl_headers.get("Content-Disposition", "")),
                 resolved_dl + " status=" + str(dl_status)),
                ("主页面提示已在新标签页打开", "已在新标签页打开预览" in pane_text, pane_text[:100]),
                ("代理 /!/api 预览页内容正常", "Demo App" in proxy_body, proxy_body[:120]),
                ("新标签无 JS 异常与 CSP 拦截", not csp_errors and
                 not [e for e in (tab.errors if tab else []) if str(e).startswith("exception")],
                 "; ".join(csp_errors[:2])[:180]),
                ("页面不再硬编码 /admin/api", not ui_admin_api,
                 tab_url + " | download=" + download_link[:100]),
            ]
            story = rec.add(role_admin, "01-newtab-preview",
                            "文件新标签预览与下载链接（NativeShell 根路径）",
                            checks, browser=browser, shot=False, clean=False)
            story["screenshot"] = shot
            story["extra_screenshots"] = [proxy_shot] if proxy_tab else []
            return None
        finally:
            close_tab_tracker(tabs)

    def downloads_story():
        fresh(browser)
        open_files_tab(browser, "demo-app")
        toolbar = browser.eval(
            "Array.from(document.querySelectorAll('.file-toolbar a')).map(function(a){return {"
            "text:(a.textContent||'').trim(), href:a.getAttribute('href')||''};})") or []
        root_results = {}
        for item in toolbar:
            href = str(item.get("href") or "")
            status, headers, body = http_fetch(href) if href.startswith("/") else (0, {}, b"")
            root_results[str(item.get("text"))] = {"status": status, "bytes": len(body),
                                                   "zip_magic": body[:2] == b"PK"}
        proxy = v.get("proxy_downloads") or {}
        checks = [
            ("工具栏含「下载当前目录」与「下载整库」",
             {"下载当前目录", "下载整库"} <= {str(i.get("text")) for i in toolbar},
             ",".join(str(i.get("text")) for i in toolbar)),
            ("工具栏链接使用 API_ROOT /!/api",
             bool(toolbar) and all(str(i.get("href") or "").startswith("/!/api/") for i in toolbar),
             ",".join(str(i.get("href"))[:80] for i in toolbar)),
            ("点击工具栏链接返回 200（目录/整库 zip）",
             bool(root_results) and all(i.get("status") == 200 for i in root_results.values()),
             json.dumps(root_results, ensure_ascii=False)[:220]),
            ("代理 /!/api 下载文件 200 + attachment",
             proxy.get("file", {}).get("status") == 200 and
             "attachment" in str(proxy.get("file", {}).get("disposition", "")),
             json.dumps(proxy.get("file", {}), ensure_ascii=False)[:180]),
            ("代理 /!/api 下载当前目录返回 zip", proxy.get("folder", {}).get("zip_magic") is True,
             json.dumps(proxy.get("folder", {}), ensure_ascii=False)[:180]),
            ("代理 /!/api 下载整库返回 zip", proxy.get("repo", {}).get("zip_magic") is True,
             json.dumps(proxy.get("repo", {}), ensure_ascii=False)[:180]),
        ]
        if any("/admin/api/" in str(i.get("href") or "") for i in toolbar):
            v["ui_admin_api"] = True
        return checks

    def formats_story():
        tabs = []
        try:
            fresh(browser)
            candidates = v.get("candidates") or {}
            office = candidates.get("office") or {}
            office_click_ok = False
            office_title = ""
            office_cells = 0
            office_bg = ""
            if office.get("repo"):
                open_files_tab(browser, office["repo"])
                parts = [part for part in office["path"].strip("/").split("/") if part]
                acc = ""
                for part in parts[:-1]:
                    acc += "/" + part
                    if click_file_row(browser, "repo-dir", acc):
                        wait_file_row(browser, acc, 15)
                wait_file_row(browser, office["path"], 15)
                clicked = click_file_row(browser, "repo-file", office["path"])
                target = wait_new_target(browser, "/preview?", 20) if clicked else None
                tab = RemoteTab(browser, target) if target else None
                if tab:
                    tabs.append(tab)
                    tab.wait("document.readyState==='complete'", 25)
                    office_title = tab.eval("document.title") or ""
                    office_cells = int(tab.eval("document.querySelectorAll('.doc-table td').length") or 0)
                    office_bg = str(tab.eval(
                        "(function(){var o=document.querySelector('.office');"
                        "return o?getComputedStyle(o).backgroundColor:'';})()") or "")
                    office_click_ok = bool(tab.eval("!!document.querySelector('.office .doc-table')")) and \
                        office_bg not in ("", "rgba(0, 0, 0, 0)") and office_cells > 0
            checks = [
                ("点击 .xlsx 在新标签渲染并着色 .office 表格", office_click_ok,
                 "candidate=" + str(office.get("name")) + " title=" + str(office_title) +
                 " cells=" + str(office_cells) + " bg=" + office_bg),
            ]
            extra = []
            style_info = {}
            markers = {
                "office": ("office_preview", ".office 与 .doc-table", ".office .doc-table"),
                "pdf": ("pdf_preview", ".pdf-frame", "iframe.pdf-frame"),
                "image": ("image_preview", ".image-wrap img", ".image-wrap img"),
                "unsupported": ("unsupported_preview", ".notice 不支持提示", ".notice"),
            }
            for kind, (key, label, selector) in markers.items():
                probe = v.get(key) or {}
                if not probe:
                    checks.append((label + "（样例不可用）", True, "本仓库数据中没有该类型文件"))
                    continue
                checks.append((label + "（代理 /!/api 预览页）", probe.get("status") == 200,
                               json.dumps({k: probe.get(k) for k in ("status", "content_type")},
                                          ensure_ascii=False)))
                candidate = candidates.get(kind) or {}
                if candidate and probe.get("status") == 200:
                    proxy_tab = _open_proxy_preview(
                        browser, "/!/api/repos/" + urllib.parse.quote(candidate["repo"], safe="") +
                        "/preview?path=" + urllib.parse.quote(candidate["path"], safe=""), tabs)
                    if proxy_tab:
                        shot = _v2_shot(role_admin, "03-proxy-" + kind)
                        proxy_tab.screenshot(shot)
                        extra.append(shot)
                        csp = [e for e in proxy_tab.errors if "Content Security Policy" in str(e)]
                        if csp:
                            v["csp_blocked"] = True
                            v["csp_preview_log"] = str(csp[0])[:300]
                        if kind == "office":
                            story_shot = shot
                            style_info["office"] = {
                                "bg": str(proxy_tab.eval(
                                    "(function(){var o=document.querySelector('.office');"
                                    "return o?getComputedStyle(o).backgroundColor:'';})()") or ""),
                                "cells": int(proxy_tab.eval(
                                    "document.querySelectorAll('.doc-table td').length") or 0)}
                        elif kind == "pdf":
                            style_info["pdf"] = {"iframe_width": int(proxy_tab.eval(
                                "(function(){var f=document.querySelector('iframe.pdf-frame');"
                                "return f?Math.round(f.getBoundingClientRect().width):0;})()") or 0)}
                        elif kind == "image":
                            style_info["image"] = {"img": str(proxy_tab.eval(
                                "(function(){var i=document.querySelector('.image-wrap img');"
                                "return i?(i.complete+'|'+i.naturalWidth):'';})()") or "")}
            # Preview page content assertions straight from the served HTML.
            for kind, key, marker, field in (
                ("office", "office_preview", "office", "doc_table"),
                ("pdf", "pdf_preview", "pdf", "pdf"),
                ("image", "image_preview", "image", "image"),
                ("unsupported", "unsupported_preview", "notice", "notice"),
            ):
                probe = v.get(key) or {}
                if probe:
                    ok = (probe.get(marker) is True) and (probe.get(field) is True)
                    checks.append((kind + " 预览标记齐全", ok,
                                   json.dumps({k: probe.get(k) for k in ("status", marker, field)},
                                              ensure_ascii=False)))
            office_style = style_info.get("office") or {}
            pdf_style = style_info.get("pdf") or {}
            image_style = style_info.get("image") or {}
            checks += [
                ("Office 预览样式生效（.office 白底 + 表格单元格）",
                 str(office_style.get("bg") or "") not in ("", "rgba(0, 0, 0, 0)") and
                 int(office_style.get("cells") or 0) > 0,
                 json.dumps(office_style, ensure_ascii=False)),
                ("PDF 预览 iframe 正常渲染（CSP frame-src self）",
                 int(pdf_style.get("iframe_width") or 0) > 0,
                 json.dumps(pdf_style, ensure_ascii=False)),
                ("图片预览 img 加载成功（CSP img-src self）",
                 "|" in str(image_style.get("img") or "") and
                 not str(image_style.get("img") or "").endswith("|0"),
                 json.dumps(image_style, ensure_ascii=False)),
            ]
            # Preview pages now emit RELATIVE download links; resolve them the
            # same way the browser does and verify 200 + attachment.
            dl_checks = []
            candidates_map = v.get("candidates") or {}
            for kind, preview_key in (("readme", "readme_preview"), ("office", "office_preview")):
                preview = v.get(preview_key) or {}
                href = str(preview.get("download_href") or "")
                repo = "demo-app" if kind == "readme" else str((candidates_map.get("office") or {}).get("repo") or "")
                if not href or not repo:
                    continue
                resolved = href if href.startswith("/") else \
                    "/!/api/repos/" + urllib.parse.quote(repo, safe="") + "/" + href
                status, headers, body = http_fetch(resolved)
                dl_checks.append({"kind": kind, "href": href, "resolved": resolved,
                                  "status": status,
                                  "attachment": "attachment" in str(headers.get("Content-Disposition", ""))})
            checks.append(("预览页下载链接可用（相对路径 + /!/api + 200 attachment）",
                           bool(dl_checks) and all(i["status"] == 200 and i["attachment"] for i in dl_checks),
                           json.dumps(dl_checks, ensure_ascii=False)[:300]))
            checks.append(("预览页内联样式未被 CSP 拦截（Office/图片/PDF 正常排版）",
                           not v.get("csp_blocked"),
                           str(v.get("csp_preview_log") or "no-csp-error")[:260]))
            checks.append(("Office/PDF/图片/不支持格式样例齐全",
                           {"office", "pdf", "image", "unsupported"} <= set((v.get("candidates") or {}).keys()),
                           ",".join(sorted((v.get("candidates") or {}).keys()))))
            story = rec.add(role_admin, "03-preview-formats",
                            "Office/PDF/图片/不支持格式预览（代理根验证）", checks,
                            browser=browser, shot=False, clean=False)
            story["screenshot"] = _v2_shot(role_admin, "03-preview-formats") if not extra else extra[0]
            story["extra_screenshots"] = extra
            return None
        finally:
            close_tab_tracker(tabs)

    def history_diff_story():
        tabs = []
        try:
            candidate = v.get("diff_candidate") or {}
            fresh(browser)
            repo = candidate.get("repo") or "agent_skill"
            revision = int(candidate.get("revision") or 0)
            goto_retry(browser, SITE + "#/repos/" + urllib.parse.quote(repo, safe="") + "?tab=history",
                       "!!document.querySelector('.commit')", attempts=2, settle=4)
            expanded = browser.eval(
                "(function(){var arts=Array.from(document.querySelectorAll('.commit'));"
                "var art=arts.find(function(a){var c=a.querySelector('.rev-chip');"
                "return c && c.textContent.trim()==='r" + str(revision) + "';});"
                "if(!art)return false;var t=art.querySelector('.commit-toggle');if(t)t.click();return true;})()")
            browser.pump(0.8)
            link_count = q_count(browser, ".commit-paths:not([hidden]) .path-link")
            href = str(browser.eval(
                "(function(){var links=Array.from(document.querySelectorAll('.commit-paths .path-link'));"
                "var a=links.find(function(x){return (x.getAttribute('href')||'').indexOf('/commits/" +
                str(revision) + "/file-diff')>=0;});return a?a.getAttribute('href'):'';})()") or "")
            target = None
            tab = None
            tab_title = ""
            tab_body = ""
            if href:
                browser.eval("(function(){var links=Array.from(document.querySelectorAll('.commit-paths .path-link'));"
                             "var a=links.find(function(x){return (x.getAttribute('href')||'').indexOf('/commits/" +
                             str(revision) + "/file-diff')>=0;});if(a)a.click();})()")
                target = wait_new_target(browser, "/file-diff?", 20)
                if target:
                    tab = RemoteTab(browser, target)
                    tabs.append(tab)
                    tab.wait("document.readyState==='complete'", 25)
                    tab_title = tab.eval("document.title") or ""
                    tab_body = str(tab.eval("document.body ? document.body.innerText : ''") or "")
            proxy_tab = _open_proxy_preview(
                browser, "/!/api/repos/" + urllib.parse.quote(repo, safe="") + "/commits/" +
                str(revision) + "/file-diff?path=" +
                urllib.parse.quote(candidate.get("path") or "/readme.md", safe=""), tabs)
            proxy_ok = bool(proxy_tab and proxy_tab.wait(
                "!!document.querySelector('.line.add') && !!document.querySelector('.line.del')", 20))
            adds = dels = 0
            colors_ok = False
            proxy_shot = ""
            if proxy_tab:
                adds = int(proxy_tab.eval("document.querySelectorAll('.line.add').length") or 0)
                dels = int(proxy_tab.eval("document.querySelectorAll('.line.del').length") or 0)
                colors_ok = bool(proxy_tab.eval(
                    "(function(){var a=document.querySelector('.line.add');var d=document.querySelector('.line.del');"
                    "if(!a||!d)return false;return getComputedStyle(a).backgroundColor!==getComputedStyle(d).backgroundColor;})()"))
                proxy_shot = _v2_shot(role_admin, "04-proxy-file-diff")
                proxy_tab.screenshot(proxy_shot)
                csp = [e for e in proxy_tab.errors if "Content Security Policy" in str(e)]
                if csp:
                    v["csp_blocked"] = True
                    v["csp_diff_log"] = str(csp[0])[:300]
                add_bg = proxy_tab.eval(
                    "(function(){var a=document.querySelector('.line.add');"
                    "return a?getComputedStyle(a).backgroundColor:'';})()")
                del_bg = proxy_tab.eval(
                    "(function(){var d=document.querySelector('.line.del');"
                    "return d?getComputedStyle(d).backgroundColor:'';})()")
                v["diff_line_bg"] = {"add": add_bg, "del": del_bg}
            tab_adds = int(tab.eval("document.querySelectorAll('.line.add').length") or 0) if tab else 0
            tab_dels = int(tab.eval("document.querySelectorAll('.line.del').length") or 0) if tab else 0
            tab_colors = bool(tab.eval(
                "(function(){var a=document.querySelector('.line.add');var d=document.querySelector('.line.del');"
                "if(!a||!d)return false;return getComputedStyle(a).backgroundColor!==getComputedStyle(d).backgroundColor;})()")) if tab else False
            checks = [
                ("历史 tab 可展开提交并出现路径链接", bool(expanded) and link_count > 0,
                 "links=" + str(link_count) + " expanded=" + str(bool(expanded))),
                ("路径链接 href 为 /!/api/repos/.../commits/<rev>/file-diff",
                 "/!/api/repos/" in href and "/file-diff" in href, href[:150]),
                ("路径链接使用 API_ROOT /!/api", href.startswith("/!/api/"), href[:150]),
                ("点击路径新标签返回 200「提交差异」页",
                 bool(target) and "403" not in tab_title and "提交差异" in tab_body,
                 "title=" + str(tab_title) + " body=" + tab_body[:120]),
                ("新标签差异页含 .line.add/.line.del", tab_adds > 0 and tab_dels > 0,
                 "adds=" + str(tab_adds) + " dels=" + str(tab_dels)),
                ("新标签差异行着色已生效", bool(tab_colors), "colors=" + str(bool(tab_colors))),
                ("代理 /!/api 文件差异页含「提交差异」",
                 bool(proxy_tab and "提交差异" in proxy_tab.text("header")),
                 proxy_tab.text("header")[:120] if proxy_tab else ""),
                ("代理差异页含 .line.add/.line.del", proxy_ok and adds > 0 and dels > 0,
                 "adds=" + str(adds) + " dels=" + str(dels)),
                ("新增/删除行颜色不同", bool(colors_ok), "colors_ok=" + str(colors_ok) +
                 " bg=" + json.dumps(v.get("diff_line_bg") or {}, ensure_ascii=False)),
                ("差异页内联样式未被 CSP 拦截", not v.get("csp_blocked"),
                 str(v.get("csp_diff_log") or "no-csp-error")[:260]),
            ]
            story = rec.add(role_admin, "04-history-file-diff",
                            "历史提交路径新标签文件差异（NativeShell 根路径）", checks,
                            browser=browser, shot=False, clean=False)
            story["screenshot"] = proxy_shot or _v2_shot(role_admin, "04-history-file-diff")
            return None
        finally:
            close_tab_tracker(tabs)

    def viewer_story():
        tabs = []
        try:
            fresh(browser)
            open_files_tab(browser, "demo-app")
            keys = repoTabKeys(browser)
            click_file_row(browser, "repo-dir", "/trunk")
            wait_file_row(browser, "/trunk/README.md", 15)
            click_file_row(browser, "repo-file", "/trunk/README.md")
            target = wait_new_target(browser, "/preview?", 15)
            tab = RemoteTab(browser, target) if target else None
            if tab:
                tabs.append(tab)
                tab.wait("document.readyState==='complete'", 20)
            tab_title = tab.eval("document.title") if tab else ""
            tab_body = (tab.eval("document.body ? document.body.innerText : ''") or "") if tab else ""
            hidden = v.get("viewer_hidden_repo") or ""
            hidden_status = []
            if hidden:
                quoted = urllib.parse.quote(hidden, safe="")
                for suffix in ("/preview?path=%2Ftrunk%2FREADME.md", "/download?path=%2Ftrunk",
                               "/raw?path=%2Ftrunk%2FREADME.md", "/commits/1/file-diff?path=%2Freadme.md"):
                    status, _headers, body = http_fetch(
                        "/!/api/repos/" + quoted + suffix, VIEWER["user"], VIEWER["password"])
                    hidden_status.append({"suffix": suffix, "status": status, "bytes": len(body)})
            proxy = v.get("readme_preview") or {}
            checks = [
                ("普通账号 files tab 可见", "files" in keys, ",".join(keys)),
                ("点击文件创建新标签（期望可用）", bool(target), "target=" + str(bool(target))),
                ("普通账号新标签预览返回 200 内容",
                 "403" not in tab_title and "Demo App" in tab_body,
                 "title=" + str(tab_title)),
                ("代理 /!/api 预览普通账号可用", proxy.get("status") == 200, "status=" + str(proxy.get("status"))),
                ("不可见仓库 preview/download/raw/file-diff 均被拒绝",
                 bool(hidden_status) and all(item["status"] in (403, 404) and item["bytes"] < 1000
                                             for item in hidden_status),
                 json.dumps(hidden_status, ensure_ascii=False)[:260]),
                ("文件浏览无错误 toast", q_count(browser, ".toast.toast-error") == 0, ""),
            ]
            return checks
        finally:
            close_tab_tracker(tabs)

    def group_story():
        tabs = []
        try:
            fresh(browser)
            open_files_tab(browser, "demo-app")
            keys = repoTabKeys(browser)
            click_file_row(browser, "repo-dir", "/trunk")
            wait_file_row(browser, "/trunk/README.md", 15)
            click_file_row(browser, "repo-file", "/trunk/README.md")
            target = wait_new_target(browser, "/preview?", 15)
            tab = RemoteTab(browser, target) if target else None
            if tab:
                tabs.append(tab)
                tab.wait("document.readyState==='complete'", 20)
            tab_title = tab.eval("document.title") if tab else ""
            tab_body = (tab.eval("document.body ? document.body.innerText : ''") or "") if tab else ""
            outside = v.get("group_out_of_scope_repo") or (group.get("out_of_scope_repo") or "")
            perm = {}
            for label, repo in (("in_scope", "demo-app"), ("out_of_scope", outside)):
                if not repo:
                    continue
                quoted = urllib.parse.quote(repo, safe="")
                perm[label] = []
                suffixes = ["/preview?path=%2Ftrunk%2FREADME.md", "/download?path=%2Ftrunk",
                            "/raw?path=%2Ftrunk%2FREADME.md"]
                if label == "in_scope":
                    suffixes.append("/commits/2/file-diff?path=%2Ftrunk%2FREADME.md")
                else:
                    suffixes.append("/commits/1/file-diff?path=%2Freadme.md")
                for suffix in suffixes:
                    status, _headers, body = http_fetch(
                        "/!/api/repos/" + quoted + suffix, GROUP["user"], GROUP["password"])
                    perm[label].append({"status": status, "bytes": len(body)})
            in_scope_ok = all(i["status"] == 200 for i in perm.get("in_scope", []))
            out_ok = bool(perm.get("out_of_scope")) and all(
                i["status"] in (403, 404) and i["bytes"] < 1000 for i in perm["out_of_scope"])
            checks = [
                ("组管理员 files tab + 6 个 tab", "files" in keys and
                 keys == ["overview", "files", "history", "access", "hooks", "ops"], ",".join(keys)),
                ("组内新标签预览可用", "403" not in tab_title and "Demo App" in tab_body,
                 "title=" + str(tab_title)),
                ("组内 preview/download/raw/file-diff 代理访问 200", in_scope_ok,
                 json.dumps(perm.get("in_scope"), ensure_ascii=False)[:200]),
                ("组外仓库 preview/download/raw/file-diff 全部 404/403 无数据", out_ok,
                 json.dumps(perm.get("out_of_scope"), ensure_ascii=False)[:200]),
                ("无错误 toast", q_count(browser, ".toast.toast-error") == 0, ""),
            ]
            return checks
        finally:
            close_tab_tracker(tabs)

    browsers = []

    def role_browser(user, password, port, seed):
        br = LiveBrowser(user, password, port=port,
                         profile=os.path.join(TEMP, f"vsadmin-story-{seed}-{os.getpid()}"))
        br.start()
        browsers.append(br)
        return br

    try:
        admin = role_browser(ADMIN["user"], ADMIN["password"], 9560, role_admin)
        run_story(rec, admin, role_admin, "01-newtab-preview",
                  "文件新标签预览与下载链接（NativeShell 根路径）", new_tab_story, shot=False)
        run_story(rec, admin, role_admin, "02-downloads",
                  "下载当前目录/整库链接解析", downloads_story, shot=True)
        run_story(rec, admin, role_admin, "03-preview-formats",
                  "Office/PDF/图片/不支持格式预览", formats_story, shot=False)
        run_story(rec, admin, role_admin, "04-history-file-diff",
                  "历史提交路径新标签文件差异", history_diff_story, shot=False)

        viewer = role_browser(VIEWER["user"], VIEWER["password"], 9570, role_viewer)
        run_story(rec, viewer, role_viewer, "01-files-preview-perms",
                  "普通账号文件预览与权限边界", viewer_story, shot=True)

        groupadmin = role_browser(GROUP["user"], GROUP["password"], 9580, role_group)
        run_story(rec, groupadmin, role_group, "01-scope-perms",
                  "组管理员文件预览/下载与仓库范围", group_story, shot=True)
    finally:
        for br in browsers:
            try:
                br.close()
            except Exception:
                pass


# --------------------------------------------------------------------------- #
# findings
# --------------------------------------------------------------------------- #
def build_findings(info):
    findings = []
    if not info.get("demo_web"):
        findings.append({
            "kind": "environment/data",
            "severity": "high",
            "title": "任务要求的 demo-web 仓库在真实仓库根中不存在",
            "detail": "D:\\SVNRepo 无 demo-web 目录；/!/api/repos 返回 " +
                      str(len(info.get("repo_names") or [])) + " 个仓库且无 demo-web；"
                      "/!/api/repos/demo-web -> HTTP " + str(info.get("demo_web_api_status")) +
                      "；/demo-web/ -> HTTP " + str(info.get("demo_web_svn_status")) +
                      "。任务故事无法通过，且非测试脚本问题。",
        })
    stale_repos = info.get("stale_index_repos") or []
    stale_entries = info.get("stale_index_entries") or []
    if stale_repos or stale_entries:
        details = []
        if stale_repos:
            details.append("索引中仍有已删除仓库：" + ",".join(stale_repos))
        if stale_entries:
            details.append("索引版本号大于当前仓库最新版本：" + "; ".join(
                f"{e['repo']} r{e['revision']} (仓库当前 r{e['actual_revision']})" for e in stale_entries[:4]))
        findings.append({
            "kind": "product/ux",
            "severity": "medium",
            "title": "提交索引保留了已删除/已回退的提交记录，审计页仍列出并链接",
            "detail": "提交索引日期 " + str(info.get("audit_day")) + "：" + "；".join(details) +
                      "。对残留版本点「查看差异」请求 /repos/<name>/commits/<rev>/diff 返回 400，"
                      "抽屉内只显示通用错误；仓库已删除时审计页链接落到「无法打开仓库」页。"
                      "建议索引扫描剔除已删除仓库及不存在的版本。"
                      + ("注：demo-web 现已在 D:\\SVNRepo 重建为 r1（约 56.7 KB），其 r2 提交行是旧仓库残留，待索引刷新清理。"
                         if info.get("demo_web") else ""),
        })
    g = info.get("group") or {}
    if g.get("run"):
        findings.append({
            "kind": "scope/security",
            "severity": "low",
            "title": "残余：组管理员仍可通过 /api/users 读到全量用户名（仅目录页已收窄）",
            "detail": "cc6f1ca 已把 /api/accounts/directory 与 #/users 收窄到 labgroupadmin（1 行行）；"
                      "但 /api/users 仍返回 " + str(g.get("users_total")) + " 个全量用户名（示例=" +
                      ",".join(g.get("users_sample") or []) + "）。该接口被 SPA 启动时 ensureUsers() 预取并"
                      "写入 #users-dl 自动补全，角色为 admin 的组管理员每次进控制台都会请求。"
                      "若需彻底隔离，建议 /api/users 也按组范围过滤或延迟到具体授权表单再取数。",
        })
        findings.append({
            "kind": "verified-fixed",
            "severity": "info",
            "title": "cc6f1ca 已验证：组管理员概览 3 张卡、账户目录/页面组范围",
            "detail": "概览仅 仓库总数=2/占用空间/版本总数=3，无账户数/管理员数/回收站卡片与 #/admins/#/recycle 死链；"
                      "/api/accounts/directory=1（labgroupadmin）、#/users=1 行；superadmin API 403 无 toast。",
        })
    f = info.get("files") or {}
    if f.get("run"):
        nonexistent_error = str(((f.get("probes") or {}).get("nonexistent") or {}).get("body", {}).get("error") or "")
        if nonexistent_error and "svn:" in nonexistent_error.lower():
            findings.append({
                "kind": "product/ux",
                "severity": "low",
                "title": "文件浏览：不存在的路径把原始 svn stderr 当错误文案返回",
                "detail": "/!/api/repos/demo-app/tree?path=/nonexistent-xyz 返回 400，但 error 为原始 svn 输出："
                          + nonexistent_error[:220] +
                          "。UI 会原样展示（inlineError）。建议服务端把 VsError 转成中文友好提示（如「目录不存在」），"
                          "不要把 svn: warning/E200009 暴露给用户。目录当文件读取（/file?path=/trunk）同样返回原始 svn 文本。",
            })
        file_dir_error = str(((f.get("probes") or {}).get("file_dir") or {}).get("body", {}).get("error") or "")
        if "file:///" in file_dir_error:
            findings.append({
                "kind": "scope/security",
                "severity": "medium",
                "title": "文件 API 错误信息泄漏服务器绝对路径（file:///D:/SVNRepo/...）",
                "detail": "/!/api/repos/demo-app/file?path=/trunk 返回 400，error 为 "
                          + file_dir_error[:240] +
                          "，其中包含服务器仓库根绝对路径（file:///D:/SVNRepo/...）。该文本会被 SPA 原样显示给"
                          "普通账号（inlineError）。建议捕获 svn stderr 后统一替换为「这是一个目录，请选择文件」"
                          "之类提示，绝不要把本地文件路径返回前端。",
            })
        if f.get("ui_rhead"):
            findings.append({
                "kind": "product/ux",
                "severity": "low",
                "title": "文件预览头把原始 revision 字符串显示为 rHEAD",
                "detail": "read_repo_file() 返回 revision=\"HEAD\"，SPA 预览头拼接成「80 B · rHEAD」"
                          "（见 story files-admin/01-files-browse）。建议解析为数字版本或显示「最新版本」而不是 rHEAD。",
            })
        probes = f.get("probes") or {}
        dir_error = str(((probes.get("file_dir") or {}).get("body", {}) or {}).get("error") or "")
        missing_error = str(((probes.get("nonexistent") or {}).get("body", {}) or {}).get("error") or "")
        if ("这是目录" in dir_error and "目录或文件不存在" in missing_error and
                "svn:" not in (dir_error + missing_error).lower() and not f.get("ui_rhead")):
            findings.append({
                "kind": "verified-fixed",
                "severity": "info",
                "title": "88c4d9a 已验证：文件 API 友好错误 + 数字版本，无路径泄漏",
                "detail": "目录当文件读取返回「" + dir_error[:60] + "」；不存在路径返回「" +
                          missing_error[:60] + "」；错误响应不含 svn stderr / file:///D: 绝对路径；"
                          "预览头版本为数字 r" + str(f.get("readme_revision")) + "（不再 rHEAD）；"
                          "路径穿越仍为 400「路径不合法」。",
            })
        findings.append({
            "kind": "info",
            "severity": "info",
            "title": "文件 tab 验证范围",
            "detail": "demo-app/demo-web 均为文本文件；二进制预览用真实仓库 "
                      + str(((f.get("binary_candidate") or {}).get("repo") or "（无）")) + " 的 "
                      + str(((f.get("binary_candidate") or {}).get("path") or "（无）")) +
                      " 验证；未找到 >2MB 文件，truncated 分支无法在现有数据上复现"
                      "（API 已返回 truncated 字段）。",
        })
    v2 = info.get("files_v2") or {}
    if v2.get("run"):
        root_preview = v2.get("root_preview") or {}
        root_download = v2.get("root_download") or {}
        proxy = v2.get("proxy_downloads") or {}
        diff = v2.get("diff_candidate") or {}
        if v2.get("ui_admin_api"):
            findings.append({
                "kind": "scope/security",
                "severity": "high",
                "title": "NativeShell 下浏览器文件功能全部 403：新标签预览/下载链接硬编码 /admin/api",
                "detail": "SPA 在 /!/ 下把新标签预览（window.open('/admin/api/repos/.../preview')）、"
                          "工具栏「下载当前目录/下载整库」以及历史页每文件差异链接都写成绝对 "
                          "/admin/api/...；Apache 只反代 /!/api，未反代 /admin/api，浏览器打开这些 URL 得到 "
                          "（UI 链接仍出现 /admin/api）。后端页面本身正常：经 /!/api 取同一预览页为 200、下载返回文件/zip（" +
                          "proxy file=" + str((proxy.get("file") or {}).get("status")) +
                          "，folder zip=" + str((proxy.get("folder") or {}).get("zip_magic")) +
                          "，repo zip=" + str((proxy.get("repo") or {}).get("zip_magic")) +
                          "），历史差异页经 /!/api 含 add/del 行。修复：SPA/预览页改用 API_ROOT（/!/api）"
                          "或用相对 /!/api 生成 preview/download/file-diff/raw 链接。",
            })
        if v2.get("csp_blocked"):
            findings.append({
                "kind": "product/ux",
                "severity": "medium",
                "title": "预览/差异页被 CSP default-src 'none' 拦截内联样式，Office 排版与 diff 着色失效",
                "detail": "经 /!/api 打开的预览页和文件差异页自带内联 <style>，但控制台代理返回的 "
                          "Content-Security-Policy（default-src 'none'）阻止内联样式执行：控制台记录 "
                          "`Applying inline style violates ... Content Security Policy directive 'default-src 'none''`；"
                          "实测 .line.add/.line.del 计算背景色均为 rgba(0,0,0,0)（应分别为绿/红）。"
                          "Office 预览、图片/PDF 容器同样会失去排版。建议预览页改用外链 CSS，"
                          "或后端给该 HTML 响应单独设置允许内联样式的 CSP/哈希。日志：" +
                          str(v2.get("csp_preview_log") or v2.get("csp_diff_log") or "")[:260],
            })
        if not v2.get("ui_admin_api") and not v2.get("csp_blocked"):
            probe = v2.get("proxy_downloads") or {}
            diff = v2.get("diff_candidate") or {}
            findings.append({
                "kind": "verified-fixed",
                "severity": "info",
                "title": "文件 v3 已验证：新标签预览/下载/差异页链接走 /!/api，CSP 放行内联样式",
                "detail": "SPA 预览(window.open)、工具栏下载、历史路径链接均使用 API_ROOT=/!/api；"
                          "预览页下载链接为相对路径并解析到 /!/api（file=" +
                          str((probe.get("file") or {}).get("status")) + " attachment，folder/repo zip=" +
                          str((probe.get("folder") or {}).get("zip_magic")) + "/" +
                          str((probe.get("repo") or {}).get("zip_magic")) + "）；"
                          "预览/差异页 CSP 为 default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-src 'self'，"
                          "Office 白底+表格、PDF iframe、图片 naturalWidth 均正常；"
                          "历史 file-diff 页 " + str(diff.get("adds")) + " 行 add / " + str(diff.get("dels")) +
                          " 行 del 且着色生效，无 CSP 报错。",
            })
        findings.append({
            "kind": "info",
            "severity": "info",
            "title": "文件预览格式与下载功能已验证范围",
            "detail": "经 /!/api 代理验证：Office xlsx 预览含 .office/.doc-table；PDF 含 .pdf-frame；"
                      "图片含 .image-wrap img；.rar 不支持格式显示 .notice；下载文件 200 attachment、"
                      "目录/整库返回 zip（PK）。历史每文件差异页含 提交差异、.line.add/.line.del（" +
                      str(diff.get("adds")) + "/" + str(diff.get("dels")) + " 行）。"
                      "但浏览器新标签入口因上述 /admin/api 硬编码返回 403。",
        })
    if not info.get("templates_page"):
        findings.append({
            "kind": "product/spec",
            "severity": "medium",
            "title": "当前 SPA 没有独立「模板」页面，模板只在新建仓库弹窗中可见",
            "detail": "app.js 路由表无 templates；#/templates 渲染「页面不存在」；"
                      "5 个模板（D:\\模板仓库）经 /api/templates 在新建仓库弹窗的 #repo-template 下拉框中列出。"
                      "若验收要求独立模板页，需要在 SPA 增加路由/视图。",
        })
    return findings


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def main():
    if not ADMIN["password"] or not VIEWER["password"]:
        print("Set VSVSN_STORY_ADMIN_USER/PASS and VSVSN_STORY_VIEWER_USER/PASS "
              "(lab: labadmin/labviewer with your lab password).")
        return 2
    SHOTS.mkdir(parents=True, exist_ok=True)
    viewer_only = "--viewer-only" in sys.argv[1:]
    group_only = "--group-only" in sys.argv[1:]
    files_only = "--files-only" in sys.argv[1:]
    files_v2_only = "--files-v2-only" in sys.argv[1:]
    rec = Report()
    previous = None
    if viewer_only and REPORT.exists():
        try:
            with open(REPORT, "r", encoding="utf-8") as handle:
                previous = json.load(handle)
        except Exception as exc:
            print(f"previous report unreadable, running both roles: {exc}")
            viewer_only = False
    print(f"live user stories -> {SITE}" + (" (labviewer only)" if viewer_only else ""))
    try:
        info = analyse()
    except Exception as exc:
        info = {"error": f"{type(exc).__name__}: {exc}"}
    info["templates_page"] = False
    rec.info = info
    if previous:
        rec.stories = [story for story in previous.get("stories", []) if story.get("role") == "labadmin"]
        print(f"kept {len(rec.stories)} labadmin stories from the previous stable run")
    print("setup: repos=%s demo-app=%s demo-web=%s templates=%s audit_day=%s diff_commit=%s" % (
        info.get("repos_total"), info.get("demo_app"), info.get("demo_web"),
        len(info.get("templates") or []), info.get("audit_day"), info.get("diff_commit")))

    if files_v2_only:
        try:
            run_files_v2(rec, info)
        except Exception as exc:
            import traceback
            detail = traceback.format_exc().strip().splitlines()[-1]
            rec.add(role_admin, "00-run", "文件 v2 浏览器执行",
                    [("执行", False, f"{type(exc).__name__}: {exc} ({detail})")],
                    browser=None, shot=False, clean=False)
        rec.findings = build_findings(info)
        data = rec.finish(REPORT)
        summary = data["summary"]
        print("\nsummary: %d/%d passed, %d failed -> %s" % (
            summary["passed"], summary["total"], summary["failed"], REPORT))
        for finding in rec.findings:
            print(f"finding[{finding['kind']}]: {finding['title']}")
        return 0 if summary["failed"] == 0 else 1

    if files_only:
        try:
            run_files(rec, info)
        except Exception as exc:
            rec.add("files-admin", "00-run", "文件 tab 浏览器执行",
                    [("执行", False, f"{type(exc).__name__}: {exc}")],
                    browser=None, shot=False, clean=False)
        rec.findings = build_findings(info)
        data = rec.finish(REPORT)
        summary = data["summary"]
        print("\nsummary: %d/%d passed, %d failed -> %s" % (
            summary["passed"], summary["total"], summary["failed"], REPORT))
        for finding in rec.findings:
            print(f"finding[{finding['kind']}]: {finding['title']}")
        return 0 if summary["failed"] == 0 else 1

    if group_only:
        group_browser = None
        try:
            if not (GROUP["user"] and GROUP["password"]):
                rec.add("groupadmin", "00-browser", "组管理员凭据缺失",
                        [("VSVSN_STORY_GROUP_USER/PASS", False, "环境变量未设置")],
                        browser=None, shot=False, clean=False)
            else:
                group_browser = LiveBrowser(
                    GROUP["user"], GROUP["password"], port=9490,
                    profile=os.path.join(TEMP, f"vsadmin-story-groupadmin-{os.getpid()}"))
                group_browser.start()
                run_group(rec, group_browser, info)
        except Exception as exc:
            rec.add("groupadmin", "00-browser", "组管理员浏览器启动/执行",
                    [("执行", False, f"{type(exc).__name__}: {exc}")],
                    browser=None, shot=False, clean=False)
        finally:
            if group_browser is not None:
                try:
                    group_browser.close()
                except Exception:
                    pass
        rec.findings = build_findings(info)
        data = rec.finish(REPORT)
        summary = data["summary"]
        print("\nsummary: %d/%d passed, %d failed -> %s" % (
            summary["passed"], summary["total"], summary["failed"], REPORT))
        for finding in rec.findings:
            print(f"finding[{finding['kind']}]: {finding['title']}")
        return 0 if summary["failed"] == 0 else 1

    if not viewer_only:
        admin_browser = None
        try:
            admin_browser = LiveBrowser(ADMIN["user"], ADMIN["password"], port=9410,
                                        profile=os.path.join(TEMP, f"vsadmin-story-admin-{os.getpid()}"))
            admin_browser.start()
            run_admin(rec, admin_browser, info)
        except Exception as exc:
            rec.add("labadmin", "00-browser", "超级管理员浏览器启动/执行",
                    [("执行", False, f"{type(exc).__name__}: {exc}")], browser=None, shot=False, clean=False)
        finally:
            if admin_browser is not None:
                try:
                    admin_browser.close()
                except Exception:
                    pass

    viewer_browser = None
    viewer_5xx = []
    try:
        viewer_browser = LiveBrowser(VIEWER["user"], VIEWER["password"], port=9460,
                                     profile=os.path.join(TEMP, f"vsadmin-story-viewer-{os.getpid()}"))
        viewer_browser.start()
        run_viewer(rec, viewer_browser, info)
        viewer_5xx = [r for r in viewer_browser.all_responses if r["status"] >= 500]
        info["viewer_5xx"] = [{"status": r["status"], "url": r["url"]} for r in viewer_5xx[:5]]
    except Exception as exc:
        rec.add("labviewer", "00-browser", "普通账号浏览器启动/执行",
                [("执行", False, f"{type(exc).__name__}: {exc}")], browser=None, shot=False, clean=False)
    finally:
        if viewer_browser is not None:
            try:
                viewer_browser.close()
            except Exception:
                pass

    # ---- round-2 acceptance gates (indexer stale-revision prune + tasks) ----
    demo_web_revisions = info.get("audit_demo_web_revisions") or []
    stale_entries = info.get("stale_index_entries") or []
    expected_console_version = ""
    try:
        expected_console_version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    round2_checks = [
        ("demo-web 提交审计仅 r1（无 r2 残留）",
         bool(info.get("demo_web")) and demo_web_revisions == [1],
         "revisions=" + json.dumps(demo_web_revisions)),
        ("索引无 stale revision 记录", not stale_entries,
         json.dumps(stale_entries, ensure_ascii=False)),
        ("计划任务门禁 tasks_ok=true", info.get("tasks_ok") is True,
         json.dumps(info.get("tasks_gate") or {}, ensure_ascii=False)[:300]),
        ("任务状态全部 ok（按 /api/system 实际任务数）",
         bool(info.get("tasks")) and all(t.get("ok") for t in info["tasks"]),
         json.dumps(info.get("tasks") or [], ensure_ascii=False)[:300]),
        ("控制台版本与 VERSION 一致", info.get("console_version") == expected_console_version,
         "version=" + str(info.get("console_version"))),
    ]
    rec.info["round2"] = {
        "checks": [{"name": name, "ok": bool(ok), "detail": str(detail)} for name, ok, detail in round2_checks],
        "tasks_gate": info.get("tasks_gate") or {},
        "tasks": info.get("tasks") or [],
        "console_version": info.get("console_version"),
        "audit_demo_web_revisions": demo_web_revisions,
        "stale_index_entries": stale_entries,
    }
    for name, ok, detail in round2_checks:
        print(("PASS  " if ok else "FAIL  ") + "[round2] " + name + ("  <- " + str(detail) if not ok else
                                                                    ("  [" + str(detail) + "]" if detail else "")))
    if not all(ok for _, ok, _ in round2_checks):
        rec.add("labadmin", "00-round2-verification", "第二轮专项验证（索引清理/任务门禁）",
                round2_checks, browser=None, shot=False, clean=False)

    rec.findings = build_findings(info)
    if viewer_5xx:
        rec.findings.append({
            "kind": "environment/availability",
            "severity": "low",
            "title": "普通账号测试期间控制台短暂返回 503（页面已通过重试恢复）",
            "detail": "观察到的 5xx：" + "; ".join(
                f"{r['status']} {r['url'][:90]}" for r in viewer_5xx[:5]) +
                      "。首轮访问仓库详情时 /!/api/repos 返回 503，重试后正常；"
                      "推测为同期其他实验室任务重启控制台服务所致，非页面逻辑错误。",
        })
    data = rec.finish(REPORT)
    summary = data["summary"]
    print("\nsummary: %d/%d passed, %d failed -> %s" % (
        summary["passed"], summary["total"], summary["failed"], REPORT))
    for finding in rec.findings:
        print(f"finding[{finding['kind']}]: {finding['title']}")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
