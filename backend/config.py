"""Central configuration for the VisualSVN Admin Console.

Everything that differs between the exploration VM and production lives here,
so a deployment only has to adjust this one file (or override via env vars).
"""
import os

# ---------------------------------------------------------------- VisualSVN --
VS_ROOT = os.environ.get("VSVSN_ROOT", r"C:\Program Files\VisualSVN Server")
VS_BIN = os.path.join(VS_ROOT, "bin")
VS_CONF = os.path.join(VS_ROOT, "conf")

def _tool(exe: str, env: str) -> str:
    """A Subversion tool: env override first, VisualSVN's bin second.

    The override exists so a source checkout can run against any Subversion
    build (TortoiseSVN ships the same binaries) without installing VisualSVN.
    """
    return os.environ.get(env) or os.path.join(VS_BIN, exe)


SVNADMIN = _tool("svnadmin.exe", "VSVSN_SVNADMIN")
SVNLOOK = _tool("svnlook.exe", "VSVSN_SVNLOOK")
SVN = _tool("svn.exe", "VSVSN_SVN")
OPENSSL = _tool("openssl.exe", "VSVSN_OPENSSL")
PS_MODULE = os.path.join(VS_ROOT, "PowerShellModules", "VisualSVN", "VisualSVN.psd1")

def _detect_repos_root() -> str:
    """Explicit VSVSN_REPOS_ROOT wins; otherwise detect from VisualSVN's httpd.conf.

    Tests and dev instances set VSVSN_REPOS_ROOT to a temp directory that has no
    htpasswd yet. The old fallback then read httpd.conf and returned the live
    repositories root, so isolated tests wrote into D:\\SVNRepo. An explicit
    environment value must be authoritative.
    """
    import re

    explicit = os.environ.get("VSVSN_REPOS_ROOT")
    if explicit:
        return explicit.rstrip("\\/")
    candidate = r"C:\Repositories"
    if os.path.isfile(os.path.join(candidate, "htpasswd")):
        return candidate
    httpd = os.path.join(VS_CONF, "httpd.conf")
    try:
        text = open(httpd, "r", encoding="utf-8", errors="replace").read()
        match = re.search(r'SVNParentPath\s+"([^"]+)"', text)
        if match:
            detected = match.group(1).replace("/", os.sep)
            if os.path.isfile(os.path.join(detected, "htpasswd")):
                return detected
    except OSError:
        pass
    return candidate


REPOS_ROOT = _detect_repos_root()
HTPASSWD = os.path.join(REPOS_ROOT, "htpasswd")

# VisualSVN may expose repositories at the root (empty prefix) or under /svn.
# Never change the server-side prefix just to make console links work.
#
# The generated httpd.conf is the source of truth. A stale task environment or
# `set "VAR="` in the wrapper (cmd deletes the variable instead of setting it to
# an empty value) previously made the console fall back to "/svn" while Apache
# served repositories at the root, so every checkout link 404'd.
def _detect_repo_url_prefix() -> str | None:
    """Return "" for a root setup, "/svn" (etc.) for a Location prefix, None if unknown."""
    import re
    httpd = os.path.join(VS_CONF, "httpd.conf")
    try:
        with open(httpd, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    for match in re.finditer(r'<Location\s+"([^"]*)"\s*>(.*?)</Location>', text, re.S | re.I):
        if "SVNParentPath" in match.group(2):
            value = match.group(1).strip()
            return "" if value in ("", "/") else "/" + value.strip("/")
    return None


_ENV_PREFIX = (os.environ.get("VSVSN_REPO_URL_PREFIX") or "").strip()
if _ENV_PREFIX.upper() == "ROOT":
    _ENV_PREFIX = ""
_DETECTED_PREFIX = _detect_repo_url_prefix()
REPO_URL_PREFIX = _ENV_PREFIX if _DETECTED_PREFIX is None else _DETECTED_PREFIX
if REPO_URL_PREFIX == "/":
    REPO_URL_PREFIX = ""
REPO_URL_PREFIX = REPO_URL_PREFIX.rstrip("/")


def repo_url(name: str) -> str:
    return (REPO_URL_PREFIX + "/" if REPO_URL_PREFIX else "/") + name

# ------------------------------------------------------------------- data --
DATA_DIR = os.environ.get("VSVSN_ADMIN_DATA", r"C:\ProgramData\VisualSVN Server\admin")
RECYCLE_DIR = os.path.join(DATA_DIR, "recycle")
STAGING_DIR = os.path.join(DATA_DIR, "staging")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
BACKUP_TRASH = os.path.join(BACKUP_DIR, ".trash")
# Daily admin.db backups live in a stable directory outside the app/data tree.
# The installer overrides this when data moves to D:.
BACKUP_DB_DIR = (os.environ.get("VSVSN_BACKUP_DB_DIR")
                 or os.path.join(os.path.dirname(DATA_DIR), "admin-backup", "db"))
DB_PATH = os.path.join(DATA_DIR, "admin.db")
BOOTSTRAP_PATH = os.path.join(DATA_DIR, "bootstrap.json")
LOG_PATH = os.path.join(DATA_DIR, "console.log")
# VisualSVN 的 Apache 日志固定在 C:\ProgramData\VisualSVN Server\logs（即使数据目录
# 搬到 D:）。历史缺陷：默认值曾按 DATA_DIR 的父目录推导成 D:\logs\...，导致采集器
# 永远读不到文件；安装器会显式注入 VSVSN_SVN_ACCESS_LOG，开发环境走这里的默认值。
VS_LOGS_DIR = (os.environ.get("VSVSN_VS_LOGS_DIR")
               or os.path.join(os.environ.get("PROGRAMDATA", r"C:\ProgramData"),
                               "VisualSVN Server", "logs"))
SVN_ACCESS_LOG = (os.environ.get("VSVSN_SVN_ACCESS_LOG")
                  or os.path.join(VS_LOGS_DIR, "svn-access.log"))
SVN_ACCESS_KEEP_DAYS = 180
# Shared secret injected by Apache; requests without it are not from the proxy.
CONSOLE_TOKEN_PATH = os.path.join(DATA_DIR, "console-token.txt")
TOKEN_HEADER = "X-Console-Token"
# Browser session cookie for the form login page
SESSION_COOKIE_NAME = "vsn_session"
SESSION_TTL = int(os.environ.get("VSVSN_SESSION_TTL", "28800"))

# Template roots are intentionally outside the repositories root: they are
# never served over SVN and never appear as repositories. Override with
# VSVSN_TEMPLATE_DIRS="D:\模板仓库;E:\other-templates".
_DEFAULT_TEMPLATE_DIRS = [
    r"D:\模板仓库",
    os.path.join(DATA_DIR, "templates"),
]
TEMPLATE_DIRS = [
    p.strip() for p in os.environ.get("VSVSN_TEMPLATE_DIRS", ";".join(_DEFAULT_TEMPLATE_DIRS)).split(";") if p.strip()
]

# ------------------------------------------------------------------ server --
HOST = os.environ.get("VSVSN_ADMIN_HOST", "127.0.0.1")
# Direct mode: expose the console on its own port without Apache/token header.
DIRECT_MODE = os.environ.get("VSVSN_DIRECT_MODE") == "1"
PORT = int(os.environ.get("VSVSN_ADMIN_PORT", "8099"))
DEV_MODE = os.environ.get("VSVSN_ADMIN_DEV") == "1"

# --------------------------------------------------------------- indexing --
# The web layer never walks 1000+ repositories on a request. A background
# thread refreshes a snapshot table; requests read that table.
INDEX_INTERVAL = int(os.environ.get("VSVSN_INDEX_INTERVAL", "120"))       # seconds between scans (1000-repo installs)
INDEX_STALE_SECONDS = int(os.environ.get("VSVSN_INDEX_STALE", "15"))     # UI "stale" indicator; reads do NOT trigger scans faster than INDEX_INTERVAL
INDEX_BATCH_SLEEP = float(os.environ.get("VSVSN_INDEX_BATCH_SLEEP", "0.005"))  # throttle per repo
SIZE_REFRESH_HOURS = int(os.environ.get("VSVSN_SIZE_REFRESH_HOURS", "24"))
ACTIVITY_DAYS = int(os.environ.get("VSVSN_ACTIVITY_DAYS", "90"))           # retention of daily commit counts
ACTIVITY_BACKFILL_DAYS = int(os.environ.get("VSVSN_ACTIVITY_BACKFILL_DAYS", "90"))
SEARCH_PATH_LIMIT = int(os.environ.get("VSVSN_SEARCH_PATH_LIMIT", "40"))   # repos scanned for a deep path search
# Wall-clock budget for one deep path search. Each repository costs one HTTP
# `svn ls -R`; on a 1047-repo/85 GB install an unbudgeted deep search measured
# 11.8 s and pinned a waitress thread. The loop checks this between repos, so
# the worst case is budget + one repository listing.
SEARCH_PATH_BUDGET_MS = int(os.environ.get("VSVSN_SEARCH_PATH_BUDGET_MS", "6000"))
# Unified diff returned to the audit drawer. 500 KB cut newly added files in
# half; 4 MB fits normal source files while still bounding the JSON response.
DIFF_LIMIT = int(os.environ.get("VSVSN_DIFF_LIMIT", str(4 * 1024 * 1024)))

# Apache authenticates the user and forwards the identity in this header.
# httpd-custom.conf sets it with `RequestHeader set`, which overwrites any
# client-supplied value, so it cannot be spoofed.
IDENTITY_HEADER = "X-Remote-User"
ALLOWED_ORIGIN_HEADER = "X-VSVN-Console"

ROLES = ("superadmin", "admin", "viewer")

REPO_NAME_RE = r"^[^\W_][\w.-]{0,63}$"  # Unicode letters/digits (Chinese too), no leading . or _
GROUP_NAME_RE = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"

DEFAULT_AUTHZ_HEADER = [
    "# This configuration file stores VisualSVN Server authorization settings. The",
    "# file is autogenerated by VisualSVN Server and is not intended to be edited",
    "# manually.",
    "#",
    "# DO NOT EDIT THIS FILE MANUALLY!",
    "#",
    "# Use VisualSVN Server Manager or VisualSVN Server PowerShell module to",
    "# configure access permissions on your server.",
]


def ensure_dirs() -> None:
    for path in (DATA_DIR, RECYCLE_DIR, STAGING_DIR, BACKUP_DIR, os.path.join(DATA_DIR, "templates")):
        os.makedirs(path, exist_ok=True)


# Hooks we allow editing from the console (name -> interpreter hint).
HOOK_NAMES = (
    "pre-commit",
    "post-commit",
    "start-commit",
    "pre-revprop-change",
    "post-revprop-change",
    "pre-lock",
    "post-lock",
    "pre-unlock",
    "post-unlock",
)
HOOK_EXTENSIONS = (".bat", ".cmd", ".ps1", ".exe", ".py", ".sh")
