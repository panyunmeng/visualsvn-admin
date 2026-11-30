"""备份类门禁三态（rc78）。

背景（生产 2026-11-27 只读取证）：`/api/system` 的 4 项备份门禁长期为红，
文案混着"没有策略把备份写到仓库盘以外"与"最近 48 小时没有备份"，
而生产其实**从未配置仓库备份策略**（backups.count=0）。看的人会以为"备份坏了"。

本测试锁定：
1) 未配置 → state=unconfigured（红仍保留，但标签与文案明确是"未配置"）；
2) 已配置但未达标 → fail；已配置且达标 → ok；
3) 4 个备份门禁都带 state；页面对 unconfigured 显示"未配置"与黄点；
4) 门槛计数文案在存在未配置项时给出"含 N 项未配置"。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-bgate-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
for sub in ("_data", "_templates", "_backup_db"):
    (ROOT / sub).mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"]}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402

CHECKS: list[tuple[str, bool, object]] = []


def check(name: str, ok: bool, detail: object = "") -> None:
    CHECKS.append((name, bool(ok), detail))


def main() -> int:
    state = app_module._backup_gate_state
    check("未配置且不达标 → unconfigured", state(False, False) == "unconfigured",
          state(False, False))
    check("未配置时即使看起来达标也标记未配置（口径优先）",
          state(False, True) == "unconfigured", state(False, True))
    check("已配置且达标 → ok", state(True, True) == "ok", state(True, True))
    check("已配置但不达标 → fail", state(True, False) == "fail", state(True, False))

    base = Path(__file__).resolve().parent.parent
    src = (base / "backend" / "app.py").read_text(encoding="utf-8")
    check("四个备份门禁都带 state", src.count('"state": _backup_gate_state(') >= 4,
          src.count('"state": _backup_gate_state('))
    check("未配置文案说明安装备份仍在执行",
          "未配置仓库备份策略" in src and "安装备份" in src)

    js = (base / "webui" / "admin" / "static" / "app.js").read_text(encoding="utf-8")
    check("页面识别 unconfigured 状态", "gate.state === 'unconfigured'" in js)
    check("页面显示「未配置」徽标", "未配置</span>" in js)
    check("门槛计数提示含未配置项", "项未配置" in js)
    css = (base / "webui" / "admin" / "static" / "styles.css").read_text(encoding="utf-8")
    check("新增黄色警示点样式", ".dot-warn" in css)

    failed = [(n, d) for n, ok, d in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name +
              (("  [" + str(detail) + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    sys.exit(code)
