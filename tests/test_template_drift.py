"""模板仓库漂移检查回归（v0.1.1-rc9 / 迭代 #22）。

覆盖：模板目录扫描、顶层目录差异比较（缺失/多余/一致度）、API 列表与 404、
权限边界。

Run:  python tests\\test_template_drift.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-template-"))
TEMPLATES = ROOT / "_templates"
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(TEMPLATES)
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
TEMPLATES.mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
template_a = TEMPLATES / "standard"
for name in ("src", "docs"):
    (template_a / name).mkdir(parents=True, exist_ok=True)
(template_a / "README.md").write_text("# template\n", encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


def main() -> int:
    store.init()
    (ROOT / "htpasswd").write_text("admin:$apr1$x\nviewer1:$apr1$y\n", encoding="utf-8")

    sources = app_module._template_sources()
    check("扫描到模板目录", "standard" in sources, sources)
    check("模板顶层条目正确",
          sorted(sources.get("standard") or []) == ["README.md", "docs", "src"],
          sources.get("standard"))

    drift = app_module._template_drift_compare(
        ["src", "docs", "README.md"], ["src", "docs", "extra"])
    check("缺失项计算", drift["missing"] == ["README.md"], drift["missing"])
    check("多余项计算", drift["extra"] == ["extra"], drift["extra"])
    check("一致度 66.7%", drift["score"] == 66.7, drift["score"])
    check("相同项 2 个", drift["common"] == ["docs", "src"], drift["common"])

    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    resp = client.get("/admin/api/templates", headers=admin)
    payload = resp.get_json() or {}
    items = payload.get("items") or []
    check("模板列表 API 200", resp.status_code == 200 and
          any(item.get("name") == "standard" and item.get("entries") == 3 for item in items),
          items)
    missing = client.get("/admin/api/templates/nope/drift?repo=x", headers=admin)
    check("不存在的模板 404", missing.status_code == 404, missing.status_code)
    no_repo = client.get("/admin/api/templates/standard/drift", headers=admin)
    check("缺少仓库参数 400", no_repo.status_code == 400, no_repo.status_code)
    denied = client.get("/admin/api/templates", headers=viewer)
    check("普通账号不能访问模板 API（403）", denied.status_code == 403, denied.status_code)

    failed = [(n, d) for n, ok, d in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + (("  [" + str(detail) + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    sys.exit(code)
