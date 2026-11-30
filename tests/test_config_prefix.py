"""The repository URL prefix must follow Apache, never a stale task env.

`set "VSVSN_REPO_URL_PREFIX="` deletes the variable in cmd, so depending on an
environment value silently fell back to /svn while Apache served repositories at
the root. config.py now reads the <Location> that owns SVNParentPath.

Run: python tests\\test_config_prefix.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile

BACKEND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
FAILS = []


def probe(httpd_body: str, env_prefix: str | None) -> str:
    root = tempfile.mkdtemp(prefix="vsadmin-cfg-")
    try:
        os.makedirs(os.path.join(root, "conf"))
        with open(os.path.join(root, "conf", "httpd.conf"), "w", encoding="utf-8") as fh:
            fh.write(httpd_body)
        env = dict(os.environ)
        env["VSVSN_ROOT"] = root
        env["VSVSN_REPOS_ROOT"] = root
        env.pop("VSVSN_REPO_URL_PREFIX", None)
        if env_prefix is not None:
            env["VSVSN_REPO_URL_PREFIX"] = env_prefix
        code = ("import sys; sys.path.insert(0, r'%s'); import config; print(config.REPO_URL_PREFIX)" % BACKEND)
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
        return out.stdout.strip()
    finally:
        shutil.rmtree(root, ignore_errors=True)


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


ROOT_HTTPD = '<Location "/">\n  SVNParentPath "C:/Repositories"\n</Location>\n'
SVN_HTTPD = '<Location "/svn">\n  SVNParentPath "C:/Repositories"\n</Location>\n'

def probe_repos_root(env_root: str) -> str:
    root = tempfile.mkdtemp(prefix="vsadmin-cfg-")
    try:
        os.makedirs(os.path.join(root, "conf"))
        with open(os.path.join(root, "conf", "httpd.conf"), "w", encoding="utf-8") as fh:
            fh.write(ROOT_HTTPD)
        env = dict(os.environ)
        env["VSVSN_ROOT"] = root
        env["VSVSN_REPOS_ROOT"] = env_root
        code = ("import sys; sys.path.insert(0, r'%s'); import config; print(config.REPOS_ROOT)" % BACKEND)
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=30)
        return out.stdout.strip()
    finally:
        shutil.rmtree(root, ignore_errors=True)


check("根路径配置推导为空前缀", probe(ROOT_HTTPD, None) == "", probe(ROOT_HTTPD, None))
check("<Location /svn> 推导为 /svn", probe(SVN_HTTPD, None) == "/svn", probe(SVN_HTTPD, None))
check("Apache 根路径覆盖陈旧 env /svn", probe(ROOT_HTTPD, "/svn") == "", probe(ROOT_HTTPD, "/svn"))
check("env ROOT 哨兵视为空前缀", probe(ROOT_HTTPD, "ROOT") == "", probe(ROOT_HTTPD, "ROOT"))

# An explicit repos root must win even if it has no htpasswd yet; otherwise
# isolated tests fell through to the live httpd.conf and wrote into D:\SVNRepo.
tmp_repos = tempfile.mkdtemp(prefix="vsadmin-repos-")
try:
    got = probe_repos_root(tmp_repos)
    check("显式 VSVSN_REPOS_ROOT 始终优先（即使没有 htpasswd）", got == tmp_repos, got)
finally:
    shutil.rmtree(tmp_repos, ignore_errors=True)

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'ALL PASSED'}")
sys.exit(1 if FAILS else 0)
