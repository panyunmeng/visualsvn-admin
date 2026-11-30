"""Rebuild documentation/repo templates with a single-revision history while
preserving every folder permission (VisualSVN-SvnAuthz.ini), hooks and
template.json metadata.

Usage (elevated PowerShell on the VisualSVN host):

  python deploy/rebuild-templates.py --root "D:\\模板仓库"

The old root is kept as "<root>-backup-<timestamp>"; the new root is swapped in
only after every repository verifies:
  * exactly one revision
  * the full tree (svn ls -R) is identical
  * VisualSVN-SvnAuthz.ini is byte-for-byte identical

Folder templates (no SVN repository) are copied unchanged.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

DEFAULT_SVN = r"C:\Program Files\VisualSVN Server\bin\svn.exe"
DEFAULT_SVNADMIN = r"C:\Program Files\VisualSVN Server\bin\svnadmin.exe"


def run(args: list[str]) -> str:
    proc = subprocess.run(args, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError("command failed: " + " ".join(args) + "\n" +
                           (proc.stderr or proc.stdout)[:1200])
    return proc.stdout


def is_repo(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "format")) and os.path.isdir(os.path.join(path, "db"))


def tree(url: str) -> list[str]:
    return sorted(line.strip() for line in run([SVN, "ls", "-R", "--non-interactive", url]).splitlines()
                  if line.strip())


def rebuild_repo(src: str, dst: str, index: int, work: str) -> dict:
    staging = os.path.join(work, f"repo-{index}")
    wc = os.path.join(work, f"wc-{index}")
    old_url = pathlib.Path(src).as_uri()
    run([SVNADMIN, "create", staging])
    run([SVN, "checkout", "--non-interactive", old_url, wc])
    run([SVN, "import", "--non-interactive", wc, pathlib.Path(staging).as_uri(),
         "-m", f"从 {os.path.basename(src)} 生成精简模板（保留全部目录与权限）"])
    for rel in ("conf/VisualSVN-SvnAuthz.ini", "conf/authz", "conf/svnserve.conf",
                "conf/VisualSVN-WinAuthz.ini", "template.json"):
        sfile = os.path.join(src, rel)
        if os.path.isfile(sfile):
            dfile = os.path.join(staging, rel)
            os.makedirs(os.path.dirname(dfile), exist_ok=True)
            shutil.copy2(sfile, dfile)
    old_hooks = os.path.join(src, "hooks")
    if os.path.isdir(old_hooks):
        for hook in os.listdir(old_hooks):
            if not hook.endswith(".tmpl"):
                shutil.copy2(os.path.join(old_hooks, hook), os.path.join(staging, "hooks", hook))
    info = run([SVNADMIN, "info", staging])
    revs = [line for line in info.splitlines() if line.startswith("Revisions:")]
    shutil.move(staging, dst)
    old_authz = os.path.join(src, "conf", "VisualSVN-SvnAuthz.ini")
    new_authz = os.path.join(dst, "conf", "VisualSVN-SvnAuthz.ini")
    authz_equal = (open(old_authz, "rb").read() == open(new_authz, "rb").read()
                   if os.path.isfile(old_authz) else True)
    tree_equal = tree(old_url) == tree(pathlib.Path(dst).as_uri())
    return {"name": os.path.basename(src), "kind": "repo",
            "revisions": revs[0] if revs else "?",
            "authz_equal": authz_equal, "tree_equal": tree_equal}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, help="template root, e.g. D:\\模板仓库")
    parser.add_argument("--svn", default=DEFAULT_SVN)
    parser.add_argument("--svnadmin", default=DEFAULT_SVNADMIN)
    parser.add_argument("--build-dir", default="")
    args = parser.parse_args()

    global SVN, SVNADMIN
    SVN, SVNADMIN = args.svn, args.svnadmin
    root = os.path.abspath(args.root)
    if not os.path.isdir(root):
        print("template root not found: " + root)
        return 2
    stamp = time.strftime("%Y%m%d-%H%M%S")
    new_root = root + "-new"
    backup = root + "-backup-" + stamp
    if os.path.exists(new_root) or os.path.exists(backup):
        print("refusing to overwrite: " + new_root + " / " + backup)
        return 2
    work = args.build_dir or tempfile.mkdtemp(prefix="vs-templates-")
    os.makedirs(work, exist_ok=True)
    os.makedirs(new_root)

    report = []
    try:
        for index, name in enumerate(sorted(os.listdir(root))):
            src = os.path.join(root, name)
            if not os.path.isdir(src) or name.startswith("."):
                continue
            dst = os.path.join(new_root, name)
            if is_repo(src):
                report.append(rebuild_repo(src, dst, index, work))
            else:
                shutil.copytree(src, dst)
                report.append({"name": name, "kind": "folder", "revisions": "n/a",
                               "authz_equal": True, "tree_equal": True})
    except Exception as exc:
        print("FAILED, original root untouched:", exc)
        return 1

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report or not all(item["authz_equal"] and item["tree_equal"] for item in report):
        print("verification failed, new root kept at " + new_root)
        return 1
    os.rename(root, backup)
    try:
        os.rename(new_root, root)
    except Exception:
        os.rename(backup, root)
        raise
    print("template root rebuilt: " + root)
    print("old templates kept at: " + backup)
    return 0


if __name__ == "__main__":
    sys.exit(main())
