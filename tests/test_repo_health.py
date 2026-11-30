"""仓库健康看板回归（v0.1.1-rc9 / 迭代 #21，rc83 扩展）。

覆盖：/system 的 repo_health 汇总（长期无提交、索引错误、无备份）、按可见范围过滤、
普通账号不可访问系统健康；rc83 增加"是否被启用备份策略覆盖"（停用策略不算）与看板出口。

Run:  python tests\\test_repo_health.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-health-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT)
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
(ROOT / "_data").mkdir(parents=True, exist_ok=True)
(ROOT / "_templates").mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import app as app_module  # noqa: E402
import store  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:300]))


def main() -> int:
    store.init()
    (ROOT / "htpasswd").write_text("admin:$apr1$x\nviewer1:$apr1$y\n", encoding="utf-8")
    now = store.now()
    old = time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime(time.time() - 120 * 86400))
    with store.connect() as conn:
        conn.executemany(
            "INSERT INTO repo_stats(name, revision, last_changed, size_bytes, indexed_at, error) "
            "VALUES (?,?,?,?,?,?)",
            [("fresh", 5, now, 10, now, ""),
             ("stale", 1, old, 10, now, ""),
             ("broken", 2, now, 10, now, "svnlook failed")])
        conn.commit()
    store.add_backup({"id": "b1", "repo": "fresh", "kind": "full", "path": "x"}, "admin")
    # rc85：版本/构建清单由 install.ps1 写进数据目录，控制台从这里读；之前清单被写到
    # 控制台从不读取的 C:\ProgramData\VisualSVN Server\admin，D: 布局下始终为空，
    # 证书门禁永远显示"未读取到证书"。
    (ROOT / "_data" / "version-manifest.json").write_text(json.dumps({
        "generated_at": "2026-11-28T06:00:00",
        "git": {"commit": "abc1234", "commit_full": "abc1234" * 5, "branch": "master",
                "dirty": False, "dirty_files": [], "release_ready": True},
        "certificate": {"subject": "cn = test", "issuer": "cn = test", "self_signed": True,
                        "days_left": 100, "pem": "x.pem"},
        "paths": {"repos_root": str(ROOT), "data_dir": str(ROOT / "_data")},
    }, ensure_ascii=False), encoding="utf-8")
    app_module._VERSION_CACHE["value"] = None
    app_module._SYSTEM_AUX["value"] = None
    # 备份策略覆盖需要真实仓库目录（vs.list_repo_names 按 format 文件识别）
    for name in ("fresh", "stale", "broken"):
        (ROOT / name).mkdir(parents=True, exist_ok=True)
        (ROOT / name / "format").write_text("5\n", encoding="ascii")
    store.create_backup_policy({"id": "pol-on", "name": "日常", "scope": {"repos": ["fresh"]},
                                "schedule": "daily 02:00", "kinds": ["hotcopy"]})
    store.create_backup_policy({"id": "pol-off", "name": "停用", "scope": {"repos": ["broken"]},
                                "schedule": "daily 03:00", "kinds": ["hotcopy"], "enabled": False})

    client = app_module.app.test_client()
    admin = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
    viewer = {"X-Remote-User": "viewer1", "X-VSVN-Console": "1"}

    resp = client.get("/admin/api/system", headers=admin)
    payload = resp.get_json() or {}
    health = payload.get("repo_health") or {}
    check("system 返回 repo_health", resp.status_code == 200 and bool(health), resp.status_code)
    check("仓库总数 3", health.get("total") == 3, health.get("total"))
    check("长期无提交 1 个", health.get("stale_count") == 1
          and (health.get("stale") or [{}])[0].get("name") == "stale", health.get("stale"))
    check("索引错误 1 个", health.get("error_count") == 1
          and (health.get("errors") or [{}])[0].get("name") == "broken", health.get("errors"))
    check("无备份 2 个（fresh 已备份）", health.get("unbacked_count") == 2
          and health.get("backed") == 1, f"{health.get('unbacked_count')}/{health.get('backed')}")
    check("stale 天数正确", (health.get("stale") or [{}])[0].get("days") == 120,
          health.get("stale"))

    # rc83：只看"有没有备份记录"会把"有旧副本、但已不在任何启用策略里"的仓库算成健康。
    check("只统计启用的备份策略", health.get("policies") == 1, health.get("policies"))
    check("启用策略覆盖 1 个仓库", health.get("covered") == 1, health.get("covered"))
    check("无策略覆盖 2 个（停用策略不算）",
          health.get("uncovered_count") == 2
          and set(health.get("uncovered") or []) == {"stale", "broken"},
          f"{health.get('uncovered_count')}/{health.get('uncovered')}")
    js = (Path(__file__).resolve().parent.parent /
          "webui" / "admin" / "static" / "app.js").read_text(encoding="utf-8")
    check("看板有「无备份策略」卡片与清单出口",
          "无备份策略" in js and "uncovered_count" in js and "不在启用策略内" in js)
    check("看板列出无任何备份的仓库", "无任何备份" in js and "repoHealth.unbacked" in js)

    # rc85：清单真的被控制台读到（否则证书门禁永久"未读取到证书"，构建信息为空）
    build = (payload.get("console") or {}).get("build") or {}
    check("控制台读到数据目录里的版本清单",
          (build.get("git") or {}).get("commit") == "abc1234", build)
    cert_gate = next((gate for gate in (payload.get("gates") or {}).get("items") or []
                      if gate.get("key") == "certificate_trusted"), {})
    check("证书门禁读到清单里的证书（不再报未读取到证书）",
          "未读取到证书" not in str(cert_gate.get("note") or "")
          and "自签" in str(cert_gate.get("note") or ""), cert_gate)
    manifest_ps1 = (Path(__file__).resolve().parent.parent /
                    "deploy" / "version-manifest.ps1").read_text(encoding="utf-8-sig")
    check("清单脚本的布局由参数传入（不再写死 C: 路径）",
          "[string]$DataDir" in manifest_ps1 and "[string]$ReposRoot" in manifest_ps1
          and "[string]$InstallRoot" in manifest_ps1
          and "-C 'C:\\vsadmin'" not in manifest_ps1
          and "Get-ChildItem 'C:\\Repositories'" not in manifest_ps1)
    install_ps1 = (Path(__file__).resolve().parent.parent /
                   "deploy" / "install.ps1").read_text(encoding="utf-8-sig")
    check("安装器把清单写进数据目录并传真实布局",
          "Join-Path $DataDir 'version-manifest.json'" in install_ps1
          and "-DataDir $DataDir -InstallRoot $InstallRoot -ReposRoot $ReposRoot" in install_ps1)

    # rc85：清单缺失时只缓存 1 分钟。否则 install 刚生成清单、verify-install 立刻查询，
    # 会读到空清单并缓存 5 分钟，页面与门禁看起来仍是"没有清单"。
    (ROOT / "_data" / "version-manifest.json").unlink()
    app_module._VERSION_CACHE.update({"at": 0.0, "value": None})
    app_module._VERSION_CACHE["value"] = None
    missing = app_module._version_manifest()
    stale_age = time.time() - float(app_module._VERSION_CACHE.get("at") or 0)
    check("清单缺失时缓存不超过 1 分钟", missing == {} and stale_age >= 200,
          (missing, stale_age))

    # rc86：备份新鲜度按"启用策略覆盖的仓库"判，而不是"全局任意一份新备份"。
    # 旧口径下只要 1 个仓库备份过，覆盖的其它仓库哪怕从未备份也算通过。
    store.create_backup_policy({"id": "pol-stale", "name": "陈旧", "scope": {"repos": ["stale"]},
                                "schedule": "daily 04:00", "kinds": ["hotcopy"]})
    app_module._SYSTEM_AUX["value"] = None
    payload3 = client.get("/admin/api/system", headers=admin).get_json() or {}
    health3 = payload3.get("repo_health") or {}
    check("策略覆盖但 48 小时内无备份的仓库被计入",
          health3.get("stale_backup_count") == 1
          and (health3.get("stale_backup") or []) == ["stale"], health3.get("stale_backup"))
    fresh_gate = next((gate for gate in (payload3.get("gates") or {}).get("items") or []
                       if gate.get("key") == "backup_fresh"), {})
    check("备份新鲜门禁按覆盖仓库判（不被任意一份新备份骗过）",
          fresh_gate.get("ok") is False and "1/2" in str(fresh_gate.get("note") or ""),
          fresh_gate)
    check("看板有「备份过期」卡片与清单出口",
          "备份过期" in js and "stale_backup_count" in js and "策略覆盖但 48 小时内无备份" in js)

    # rc87：完整性校验结果没有时效——一年前"校验通过"也会让门禁一直绿。
    # 完整性任务每周日 05:00 跑，门禁按 8 天（一个周期 + 1 天）判断结果是否还代表现状。
    def integrity_gate(days_ago: int, latest_failed: int = 0, checked: int = 10) -> dict:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S+08:00",
                              time.localtime(time.time() - days_ago * 86400))
        store.set_meta("backup_integrity", json.dumps({
            "last_run": stamp, "scope": "latest", "checked": checked, "ok": checked,
            "failed": [], "latest_failed": latest_failed, "coverage_pct": 100,
            "by_backup": {},
        }, ensure_ascii=False))
        app_module._SYSTEM_AUX["value"] = None
        payload4 = client.get("/admin/api/system", headers=admin).get_json() or {}
        return next((gate for gate in (payload4.get("gates") or {}).get("items") or []
                     if gate.get("key") == "backup_integrity_ok"), {})

    fresh_gate = integrity_gate(2)
    check("2 天前的完整性校验算通过",
          fresh_gate.get("ok") is True and "2 天前" in str(fresh_gate.get("note") or ""),
          fresh_gate)
    stale_gate = integrity_gate(30)
    check("30 天前的校验结果不再算通过（提示重新校验）",
          stale_gate.get("ok") is False and "超过 8 天" in str(stale_gate.get("note") or ""),
          stale_gate)
    failed_gate = integrity_gate(1, latest_failed=1)
    check("最新副本校验失败仍然红", failed_gate.get("ok") is False, failed_gate)

    # rc88：演练门禁按"开启了演练的启用策略"逐个判。旧口径是全局任意一个仓库最近
    # 演练过就算通过，策略作用域里一次都没跑过也看不出来。
    def drill_gate() -> dict:
        app_module._SYSTEM_AUX["value"] = None
        payload5 = client.get("/admin/api/system", headers=admin).get_json() or {}
        return next((gate for gate in (payload5.get("gates") or {}).get("items") or []
                     if gate.get("key") == "drill_recent"), {})

    gate0 = drill_gate()
    check("启用策略未开启自动演练时给出可执行提示",
          gate0.get("ok") is False and "未开启自动演练" in str(gate0.get("note") or ""), gate0)

    store.update_backup_policy("pol-on", drill_enabled=True)
    store.add_drill({"id": "d1", "repo": "fresh", "ok": True})
    gate1 = drill_gate()
    check("开启演练的策略在作用域内有通过演练 → 门禁通过",
          gate1.get("ok") is True and "1 个策略" in str(gate1.get("note") or ""), gate1)

    store.update_backup_policy("pol-stale", drill_enabled=True)
    gate2 = drill_gate()
    check("策略作用域内没有演练 → 点名缺演练的策略",
          gate2.get("ok") is False and "陈旧" in str(gate2.get("note") or ""), gate2)

    old_stamp = time.strftime("%Y-%m-%dT%H:%M:%S+08:00",
                              time.localtime(time.time() - 60 * 86400))
    with store.connect() as conn:
        conn.execute("UPDATE backup_drills SET created_at = ? WHERE id = 'd1'", (old_stamp,))
        conn.commit()
    gate3 = drill_gate()
    check("超过 45 天的演练不再算数", gate3.get("ok") is False, gate3)

    denied = client.get("/admin/api/system", headers=viewer)
    check("普通账号不能看系统健康（403）", denied.status_code == 403, denied.status_code)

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
