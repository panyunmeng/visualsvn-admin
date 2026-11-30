"""Run the offline regression tests that work without a VisualSVN installation.

`run_release_checks.py` is the internal release gate: it drives a real console,
real repositories and the internal deployment layout, so it cannot run in a
fresh clone. This runner keeps the subset that only needs Python + the vendored
dependencies, and skips the ones that talk to a live server or a real
VisualSVN/D: layout.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent

SKIP = {
    # need a live console / real repositories under a VisualSVN layout
    "test_backup_retention.py",
    "test_board_visibility.py",
    "test_deploy_scripts.py",
    "test_disabled_account_delete.py",
    "test_prod_inspect.py",
    "test_prune_log_rewrites.py",
    "test_repo_browse.py",
    "test_repo_tags.py",
    "test_retention.py",
    "test_svnlook_baseline.py",
    "test_svnlook_unicode.py",
    "test_system_tasks.py",
    "test_template_copy.py",
    "test_ui_release_guards.py",
    "test_user_stories.py",
}


def main() -> int:
    files = sorted(p for p in HERE.glob("test_*.py") if p.name not in SKIP)
    failed = []
    for path in files:
        print(f"== {path.name}", flush=True)
        proc = subprocess.run([sys.executable, str(path)], cwd=ROOT)
        if proc.returncode != 0:
            failed.append(path.name)
    print(f"\n{len(files) - len(failed)}/{len(files)} 通过")
    if failed:
        print("失败：" + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
