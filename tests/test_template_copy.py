"""Template copy must not fail on read-only SVN files.

Production hit `[WinError 5] ... tplrepo-*\\repo\\db\\revs\\0\\0` when a template
repository was copied to C:\\Windows\\TEMP and then moved to D:\\: shutil.move
across volumes copies and then rmtree()s the read-only source files. The copy now
stages on the destination volume and renames.

Run: python tests\\test_template_copy.py
"""
from __future__ import annotations

import os
import shutil
import stat
import sys
import tempfile

ROOT = tempfile.mkdtemp(prefix="vsadmin-tpl-")
os.environ["VSVSN_REPOS_ROOT"] = ROOT
os.environ["VSVSN_ADMIN_DATA"] = os.path.join(ROOT, "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = os.path.join(ROOT, "_backup_db")
os.makedirs(os.path.join(ROOT, "_backup_db"), exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = os.path.join(ROOT, "templates")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend"))

import vs  # noqa: E402

FAILS = []


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


def make_template(name: str) -> None:
    """A real SVN repo whose format/rev files are read-only, like production."""
    repo = os.path.join(ROOT, "templates", name)
    os.makedirs(os.path.dirname(repo), exist_ok=True)
    proc = vs._run([vs.config.SVNADMIN, "create", repo])
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr)
    for rel in ("format", os.path.join("db", "format"),
                os.path.join("db", "revs", "0", "0")):
        os.chmod(os.path.join(repo, rel), stat.S_IREAD)


try:
    make_template("tpl-ro")
    vs.invalidate()

    vs.create_repo("from-template", "tpl-ro")
    target = os.path.join(ROOT, "from-template")
    check("只读模板仓库可复制", os.path.isfile(os.path.join(target, "format")), target)
    check("新仓库 revs 文件可写",
          not (os.stat(os.path.join(target, "db", "revs", "0", "0")).st_file_attributes
               & stat.FILE_ATTRIBUTE_READONLY))
    leftovers = [n for n in os.listdir(ROOT) if n.startswith(".tplrepo-")]
    check("不残留 .tplrepo-* 临时目录", not leftovers, leftovers)
    check("UUID 已重设", bool(vs._run([vs.config.SVNLOOK, "uuid", target]).stdout.strip()))

    # _rmtree_force is the other half of the fix: plain rmtree fails on these.
    victim = os.path.join(ROOT, "victim")
    os.makedirs(victim)
    ro = os.path.join(victim, "ro-file")
    with open(ro, "w", encoding="utf-8") as fh:
        fh.write("x")
    os.chmod(ro, stat.S_IREAD)
    vs._rmtree_force(victim)
    check("_rmtree_force 可清理只读文件", not os.path.exists(victim))
finally:
    for base, _dirs, files in os.walk(ROOT):
        for name in files:
            try:
                os.chmod(os.path.join(base, name), stat.S_IWRITE)
            except OSError:
                pass
    shutil.rmtree(ROOT, ignore_errors=True)

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'ALL PASSED'}")
sys.exit(1 if FAILS else 0)
