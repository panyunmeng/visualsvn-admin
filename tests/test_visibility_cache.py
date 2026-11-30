"""Checks for the 1000-repository visibility fix (authz snapshot + groups cache).

Runs against a temporary repository root, so it is safe on a live server:

  python tests\\test_visibility_cache.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

ROOT = tempfile.mkdtemp(prefix="vsadmin-vis-")
os.environ["VSVSN_REPOS_ROOT"] = ROOT
os.environ["VSVSN_ADMIN_DATA"] = os.path.join(ROOT, "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = os.path.join(ROOT, "_backup_db")
os.makedirs(os.path.join(ROOT, "_backup_db"), exist_ok=True)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import groups  # noqa: E402
import vs  # noqa: E402
import app  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


def make_repo(name, body):
    folder = os.path.join(ROOT, name)
    os.makedirs(os.path.join(folder, "conf"), exist_ok=True)
    with open(os.path.join(folder, "format"), "w", encoding="ascii") as fh:
        fh.write("5\n")
    with open(os.path.join(folder, "conf", "VisualSVN-SvnAuthz.ini"), "w", encoding="utf-8") as fh:
        fh.write(body)


def write_authz(name, body):
    with open(os.path.join(ROOT, name, "conf", "VisualSVN-SvnAuthz.ini"), "w", encoding="utf-8") as fh:
        fh.write(body)


try:
    make_repo("alpha", "[/]\nalice = rw\n@group1 = r\n")
    make_repo("beta", "[/]\n[/src]\nalice = r\n")
    make_repo("delta", "[/]\nalice = rw\n@missing_group = r\n")

    with open(os.path.join(ROOT, "groups.conf"), "w", encoding="utf-8") as fh:
        fh.write("[groups]\ngroup1 = alice,bob\n")

    vs._build_authz_snapshot()
    check("快照提供 authz 规则", vs.authz_sections("alpha").get("/", {}).get("alice") == "rw",
          vs.authz_sections("alpha"))

    # External edit: stays invisible until the next scan rebuilds the snapshot.
    write_authz("alpha", "[/]\nalice = r\n")
    check("外部修改不破坏快照（仍是旧值）", vs.authz_sections("alpha").get("/", {}).get("alice") == "rw")
    vs._build_authz_snapshot()
    check("下一次扫描拾取外部修改", vs.authz_sections("alpha").get("/", {}).get("alice") == "r")

    # Restore the rw rule used by the scope assertions below and rebuild.
    vs.write_authz("alpha", "[/]\nalice = rw\n@group1 = r\n")
    vs._build_authz_snapshot()

    # Internal write must be visible immediately (no scan needed).
    vs.write_authz("epsilon", "[/]\nepsilon_user = rw\n")
    check("authz 写入立即更新快照",
          vs.authz_sections("epsilon").get("/", {}).get("epsilon_user") == "rw",
          vs.authz_sections("epsilon"))

    # groups.conf mtime cache still sees edits.
    first = groups.list_groups()
    with open(os.path.join(ROOT, "groups.conf"), "w", encoding="utf-8") as fh:
        fh.write("[groups]\ngroup1 = alice,bob\ngroup2 = carol\n")
    second = groups.list_groups()
    check("groups.conf 修改可见", len(second) == 2 and first != second, f"{first} -> {second}")

    # Viewer scope: alpha rw at root, beta readable via /src (partial), delta
    # references a missing group and therefore must not be readable.
    vs._build_authz_snapshot()
    scope = app._user_scope("alice", "viewer")
    check("viewer 根权限仓库可读", "alpha" in scope["readable"], scope)
    check("viewer 根权限仓库可写", "alpha" in scope["writable"], scope)
    check("viewer 子目录授权仓库可见且标记部分",
          "beta" in scope["readable"] and "beta" in scope["partial"], scope)
    check("缺组仓库对所有人不可见", "delta" not in scope["readable"], scope)
    check("viewer 范围不包含未授权仓库", "epsilon" not in scope["readable"], scope)
finally:
    shutil.rmtree(ROOT, ignore_errors=True)

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'ALL PASSED'}")
sys.exit(1 if FAILS else 0)

