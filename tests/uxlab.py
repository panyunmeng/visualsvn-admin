"""Isolated UX lab: latest working-tree console + copied repos + Edge (CDP).

Why: the installed console under ``C:\\ProgramData\\VisualSVN Server\\vsadmin``
may lag behind the working tree, and pointing a console at the real
``D:\\SVNRepo`` would let a UI experiment delete production repositories.  Each
lab therefore runs ``backend/run.py`` from source in DirectMode with a throw-away
data dir and a *copy* of a few repositories (ASCII aliases, because svnlook in a
non-elevated session mangles non-ASCII argv paths).

Example (run from a throw-away script, not from the repo tests):

    import sys; sys.path.insert(0, r"C:\\vsadmin\\tests")
    from uxlab import Lab

    lab = Lab("review-a")
    try:
        lab.start()
        browser = lab.browser()          # logged in as admin (superadmin)
        browser.goto(lab.base + "/repo/proj-pdf?tab=files", settle=4)
        browser.screenshot(str(lab.shots / "files.png"))
    finally:
        lab.stop()

The lab listens on 127.0.0.1 only; it never touches ``D:\\SVNRepo``,
``D:\\VSAdminData`` or the installed console.
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
TESTS = ROOT / "tests"
WALK = ROOT / "docs" / "walk"
STAGE = Path(os.environ.get("VSVSN_UX_STAGE", tempfile.gettempdir())) / "vsadmin-ux-stage"

# alias -> real repository under D:\\SVNRepo.  ASCII aliases keep svnlook happy.
REPOS = {
    "proj-pdf": "26218_DEM.GJ.GDJ206_SampleRailSaw1810EA",  # pdf/docx/xlsx/jpg/zip
    "agent_skill": "agent_skill",                            # md/png/docx/zip
    "BLDCSoftPublicLibrary": "BLDCSoftPublicLibrary",        # C / H code
    "demo-app": "demo-app",                                  # small README
}
TEMPLATES = {
    "tpl-public": "00000仓库模板-公共",
    "tpl-dept1": "00000仓库模板-1部",
    "tpl-secret": "00000仓库模板-绝密",
}
DEFAULT_USER = "admin"

# Real production (latest code, 1045 real Chinese-named repositories).  READ-ONLY:
# browsing/preview only.  Never POST/PUT/DELETE here.
#
# Headless Edge on this VM refuses the name svn.example.com
# (net::ERR_BLOCKED_BY_CLIENT), while the LAN IP works and serves the same site,
# so tests use the IP.  The displayed checkout URLs will therefore show the IP.
PROD_HOST = "svn.example.com"
PROD_BASE = "http://192.0.2.11"
PROD_USER = "admin"
PROD_PASS = "CHANGE_ME"


def free_port(start: int = 8140) -> int:
    for port in range(start, start + 200):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free port")


def _make_writable(path: Path) -> None:
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                os.chmod(os.path.join(base, name), 0o666)
            except OSError:
                pass


def prepare_stage(force: bool = False) -> Path:
    """Copy the sample repositories/templates once, shared by every lab.

    同一个 STAGE 会被 ux_gate 与多个回归测试共用，且曾出现 rmtree 因文件被占
    （另一个仍存活的 lab/Edge 实例）静默失败后 mkdir 撞 WinError 183 的情况：
    这里先重试删除，再按 alias 逐个补齐，任何阶段都可重复执行。
    """
    marker = STAGE / ".ready"
    if marker.is_file() and not force:
        return STAGE
    for attempt in range(5):
        if STAGE.exists():
            shutil.rmtree(STAGE, ignore_errors=True)
        if not STAGE.exists():
            break
        time.sleep(0.5)
    (STAGE / "repos").mkdir(parents=True, exist_ok=True)
    (STAGE / "templates").mkdir(parents=True, exist_ok=True)
    for alias, name in REPOS.items():
        target = STAGE / "repos" / alias
        if target.exists():
            continue
        src = Path(r"D:\SVNRepo") / name
        if not (src / "format").is_file():
            raise RuntimeError(f"sample repository missing: {src}")
        shutil.copytree(src, target)
    for alias, name in TEMPLATES.items():
        target = STAGE / "templates" / alias
        if target.exists():
            continue
        src = Path(r"D:\模板仓库") / name
        if not (src / "format").is_file():
            raise RuntimeError(f"template repository missing: {src}")
        shutil.copytree(src, target)
    try:
        shutil.copy2(r"D:\SVNRepo\htpasswd", STAGE / "htpasswd")
    except OSError:
        (STAGE / "htpasswd").write_text("", encoding="ascii")
    for path in (STAGE / "repos", STAGE / "templates"):
        _make_writable(path)
    marker.write_text("ok", encoding="ascii")
    return STAGE


class Lab:
    def __init__(self, name: str, user: str = DEFAULT_USER):
        self.name = name
        self.user = user
        self.root = Path(tempfile.mkdtemp(prefix=f"vsadmin-ux-{name}-"))
        self.repos = self.root / "repos"
        self.data = self.root / "data"
        self.templates = self.root / "templates"
        self.port = 0
        self.base = ""
        self.proc: subprocess.Popen | None = None
        self.log_path = self.data / "console.log"
        self.shots = WALK / f"ux-{name}"
        self._browsers: list = []

    # ------------------------------------------------------------------ setup --
    def _prepare_dirs(self) -> None:
        stage = prepare_stage()
        shutil.copytree(stage / "repos", self.repos)
        shutil.copytree(stage / "templates", self.templates)
        shutil.copy2(stage / "htpasswd", self.repos / "htpasswd")
        _make_writable(self.repos)
        self.data.mkdir(parents=True, exist_ok=True)
        (self.data / "bootstrap.json").write_text(
            json.dumps({"superadmins": [self.user], "admins": [], "viewers": []}),
            encoding="utf-8")
        self.shots.mkdir(parents=True, exist_ok=True)

    def _env(self) -> dict:
        env = dict(os.environ)
        env.pop("VSVSN_ROOT", None)
        env.update({
            "VSVSN_ADMIN_DATA": str(self.data),
            "VSVSN_BACKUP_DB_DIR": str(self.data / "_backup_db"),
            "VSVSN_REPOS_ROOT": str(self.repos),
            "VSVSN_TEMPLATE_DIRS": str(self.templates),
            "VSVSN_REPO_URL_PREFIX": "ROOT",
            "VSVSN_DIRECT_MODE": "1",
            "VSVSN_ADMIN_DEV": "0",
            "VSVSN_ADMIN_HOST": "127.0.0.1",
            "VSVSN_ADMIN_PORT": str(self.port),
            "VSVSN_INDEX_INTERVAL": "30",
            "VSVSN_INDEX_STALE": "1",
            # Several agents share one 2-core VM in acceptance runs; do not let
            # the console self-exit because a request queued too long.
            "VSVSN_HANG_SECONDS": "600",
        })
        return env

    # ------------------------------------------------------------------ start --
    def start(self, timeout: float = 90.0) -> "Lab":
        self._prepare_dirs()
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            [sys.executable, str(BACKEND / "run.py")],
            cwd=str(BACKEND), env=self._env(),
            stdout=log, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        end = time.time() + timeout
        while time.time() < end:
            if self.proc.poll() is not None:
                break
            try:
                req = urllib.request.Request(self.base + "/admin/api/health")
                req.add_header("X-Remote-User", self.user)
                with urllib.request.urlopen(req, timeout=3) as resp:
                    if resp.status == 200:
                        return self
            except Exception:
                pass
            time.sleep(0.5)
        tail = ""
        try:
            tail = "\n".join(self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-25:])
        except OSError:
            pass
        raise RuntimeError(f"console did not start on {self.base}\n{tail}")

    # --------------------------------------------------------------- browser --
    def browser(self, user: str | None = None, width: int = 1440, height: int = 1000):
        """Headless Edge logged in by injecting X-Remote-User (DirectMode only)."""
        sys.path.insert(0, str(TESTS))
        from cdp import Browser as CdpBrowser

        identity = user or self.user
        browser = CdpBrowser(port=free_port(9300), profile=tempfile.mkdtemp(prefix="ux-cdp-"))
        browser.start()
        browser._send("Network.setExtraHTTPHeaders",
                      {"headers": {"X-Remote-User": identity}})
        if (width, height) != (1440, 1000):
            self.resize(browser, width, height)
        self._browsers.append(browser)
        return browser

    @staticmethod
    def resize(browser, width: int, height: int) -> None:
        browser._send("Emulation.setDeviceMetricsOverride",
                      {"width": width, "height": height,
                       "deviceScaleFactor": 1, "mobile": False})

    def shot(self, browser, name: str) -> str:
        path = self.shots / (name if name.endswith(".png") else name + ".png")
        browser.screenshot(str(path))
        return str(path)

    # ------------------------------------------------------------------- stop --
    def stop(self) -> None:
        for browser in self._browsers:
            try:
                browser.close()
            except Exception:
                pass
        self._browsers = []
        if self.proc and self.proc.poll() is None:
            subprocess.run(["taskkill", "/PID", str(self.proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        self.proc = None
        _make_writable(self.root)
        shutil.rmtree(self.root, ignore_errors=True)


def prod_browser(width: int = 1440, height: int = 1000,
                 user: str = PROD_USER, password: str = PROD_PASS,
                 base: str = PROD_BASE):
    """Headless Edge against the REAL production site, authenticated with Basic.

    Read-only by policy: use it to inspect real repositories, Chinese paths,
    large files and Apache CSP behaviour.  Do not submit forms or call
    POST/PUT/DELETE endpoints through it.

        browser = prod_browser()
        browser.goto(PROD_BASE + "/!/#/repos", settle=4)
    """
    import base64

    sys.path.insert(0, str(TESTS))
    from cdp import Browser as CdpBrowser

    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    browser = CdpBrowser(port=free_port(9400), profile=tempfile.mkdtemp(prefix="prod-cdp-"))
    browser.start()
    browser._send("Network.setExtraHTTPHeaders",
                  {"headers": {"Authorization": "Basic " + token}})
    if (width, height) != (1440, 1000):
        Lab.resize(browser, width, height)
    return browser


SIM_JSON = Path(tempfile.gettempdir()) / "vsadmin-sim.json"


def sim_info() -> dict:
    """读取 sim_production.py 写下的连接信息（base/user/root）。"""
    return json.loads(SIM_JSON.read_text(encoding="utf-8"))


def sim_browser(user: str | None = None, password: str | None = None,
                base: str | None = None, width: int = 1440, height: int = 1000):
    """连“模拟生产环境”（tests/sim_production.py）的无头 Edge，Basic 凭据自动注入。

    需要先用后台任务启动 `python tests\\sim_production.py`（它写 %TEMP%\\vsadmin-sim.json）。
    """
    info = sim_info()
    base = base or info["base"]
    user = user or info.get("user", DEFAULT_USER)
    password = password or info.get("password", "CHANGE_ME")
    sys.path.insert(0, str(TESTS))
    from cdp import Browser as CdpBrowser

    token = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    browser = CdpBrowser(port=free_port(9300), profile=tempfile.mkdtemp(prefix="sim-cdp-"))
    browser.start()
    browser._send("Network.setExtraHTTPHeaders",
                  {"headers": {"Authorization": "Basic " + token}})
    if (width, height) != (1440, 1000):
        Lab.resize(browser, width, height)
    return browser


def sim_shot(browser, name: str) -> str:
    """模拟生产环境的验收截图目录：docs/walk/sim/。"""
    folder = WALK / "sim"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name if name.endswith(".png") else name + ".png")
    browser.screenshot(str(path))
    return str(path)


def prod3_shot(browser, name: str, agent: str = "general") -> str:
    """真实生产第三轮只读验收截图：docs/walk/prod3-<agent>/。"""
    folder = WALK / ("prod3-" + agent)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name if name.endswith(".png") else name + ".png")
    browser.screenshot(str(path))
    return str(path)


def prod2_shot(browser, name: str, agent: str = "general") -> str:
    """真实生产只读验收截图：docs/walk/prod2-<agent>/。"""
    folder = WALK / ("prod2-" + agent)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name if name.endswith(".png") else name + ".png")
    browser.screenshot(str(path))
    return str(path)


def prod_shot(browser, name: str) -> str:
    """Screenshot helper for production read-only walks."""
    folder = WALK / "ux-prod"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (name if name.endswith(".png") else name + ".png")
    browser.screenshot(str(path))
    return str(path)


def quick_check(lab: Lab) -> dict:
    """A few sanity reads so a teammate notices a broken lab immediately."""
    sys.path.insert(0, str(TESTS))
    browser = lab.browser()
    result = {}
    try:
        browser.goto(lab.base + "/repo/proj-pdf?tab=files", settle=5)
        browser.wait_for("#repo-file-list .file-row", 20)
        result["rows"] = browser.eval("document.querySelectorAll('#repo-file-list .file-row').length") or 0
        result["title"] = browser.text("title")
        result["errors"] = browser.errors()[:5]
        lab.shot(browser, "sanity")
    finally:
        browser.close()
    return result
