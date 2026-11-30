"""Measure the authz cost that made 1000-repository installations slow.

Old request path (per visibility rebuild): open + parse every authz file, then
read groups.conf once per repository. New path: dict lookups over the snapshot
published by the indexer.
"""
import os
import sys
import tempfile
import time

root = tempfile.mkdtemp(prefix="vsadmin-authz-bench-")
os.environ["VSVSN_REPOS_ROOT"] = root
os.environ["VSVSN_ADMIN_DATA"] = os.path.join(root, "_data")

sys.path.insert(0, r"C:\vsadmin\backend")
import vs  # noqa: E402

COUNT = 1000
rules = (
    "[/trunk]\n"
    "svnadmin = rw\n@group1-hard = rw\n@engineer = r\n* = r\n"
    "[/trunk/src]\n"
    "svnadmin = rw\n@group1-soft = rw\n"
)

t0 = time.time()
for i in range(COUNT):
    name = f"repo{i:04d}"
    conf = os.path.join(root, name, "conf")
    os.makedirs(conf, exist_ok=True)
    with open(os.path.join(root, name, "format"), "w", encoding="ascii") as fh:
        fh.write("5\n")
    with open(os.path.join(conf, "VisualSVN-SvnAuthz.ini"), "w", encoding="utf-8") as fh:
        fh.write(rules)
print(f"created {COUNT} fake repos in {time.time() - t0:.1f}s")

t0 = time.time()
total_rules = 0
for i in range(COUNT):
    sections = vs.parse_authz(vs.read_authz(f"repo{i:04d}"))
    total_rules += len(sections)
old = time.time() - t0
print(f"old path  (read+parse {COUNT} files) : {old * 1000:.0f} ms ({total_rules} sections)")

sections_by_repo = {f"repo{i:04d}": vs.parse_authz(rules) for i in range(COUNT)}
t0 = time.time()
hits = 0
for i in range(COUNT):
    sections = sections_by_repo.get(f"repo{i:04d}") or {}
    for path, rules_ in sections.items():
        if "svnadmin" in rules_ or "@group1-hard" in rules_:
            hits += 1
new = time.time() - t0
print(f"new path  (snapshot dict lookups)    : {new * 1000:.0f} ms ({hits} hits)")
print(f"speedup: {old / max(new, 1e-6):.0f}x")

t0 = time.time()
for _ in range(COUNT):
    with open(os.path.join(root, "groups.conf"), "w", encoding="utf-8") as fh:
        fh.write("[groups]\n@group1-hard = a,b,c\n")
g = time.time() - t0
print(f"1000 x groups.conf reads            : {g * 1000:.0f} ms")

import shutil  # noqa: E402
shutil.rmtree(root, ignore_errors=True)
