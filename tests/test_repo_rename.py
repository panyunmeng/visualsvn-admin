"""控制台自建/复制仓库的改名回归（rc27 第 3 视角验收 P1）。

缺陷现象：控制台里「新建仓库」「复制仓库」造出来的仓库，之后「重命名」必失败，
弹窗直接显示 PowerShell 英文异常 `Rename-SvnRepository : 找不到 ... PS_Svn_Repository
对象`。复核后确认是两个叠加的缺陷，不是“仓库没登记进 VisualSVN”：

1. `Rename-SvnRepository` 在 VisualSVN 的 CDXML 里声明 `ConfirmImpact="High"`，
   默认会要求确认；`vs._ps()` 用 `-NonInteractive` 运行，确认提示变成
   “Read and Prompt functionality is not available” 错误。**原生仓库同样改名失败**，
   补 `-Confirm:$false` 后才能在非交互会话里执行。
2. 该 cmdlet 按名字在 VisualSVN 的 `RepositoriesRoot` 下解析仓库。控制台的
   `REPOS_ROOT` 是独立配置（开发/实验室指向临时目录），这类目录里的仓库 cmdlet
   永远找不到 —— 但建仓/复制/删除/权限都只走文件系统，功能本身正常。对这种
   “VisualSVN 确实不管理”的情况，改名回退为同卷目录改名（与删除/恢复一致）。

本文件覆盖：控制台建的仓可以改名、同名/源缺失拒绝、未完成事务与锁定文件给中文
错误而不是英文异常、原生（cmdlet）路径行为不变、错误文案不出现
`PS_Svn_Repository`/英文堆栈、API 层审计记录 `rename_fallback=fs`。

Run:  python tests\\test_repo_rename.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-repo-rename-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT / "repos")
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
# 这些后台线程会自己扫描临时仓库，和本测试的固定数据抢时序
os.environ["VSVSN_DISABLE_DOC_COMPLETENESS_THREAD"] = "1"
os.environ["VSVSN_DISABLE_QUALITY_REPORT_THREAD"] = "1"
os.environ["VSVSN_DISABLE_REPO_TAGS_THREAD"] = "1"
for env_dir in ("repos", "_data", "_backup_db", "_templates"):
    (ROOT / env_dir).mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    json.dumps({"superadmins": ["admin"], "admins": [], "viewers": []}), encoding="utf-8")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import vs  # noqa: E402

FAILS: list[str] = []
ERROR_TEXTS: list[str] = []
# 宿主机通常没有 VisualSVN/Subversion 二进制；VM 上有。带 svnadmin 时用真实仓库，
# 否则造一个只含改名所需文件的最小 FSFS 骨架（format + db/current）。
REAL_SVN = os.path.isfile(vs.config.SVNADMIN)


def check(name: str, ok: bool, detail: object = "") -> None:
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


def make_repo(name: str) -> None:
    if REAL_SVN:
        vs.create_repo(name)
        return
    path = vs.repo_path(name)
    for rel in ("db/transactions", "db/txn-protorevs", "db/revs/0", "conf", "locks", "hooks"):
        os.makedirs(os.path.join(path, *rel.split("/")), exist_ok=True)
    for rel, text in (
        ("format", "5\n"),
        ("db/format", "5\n"),
        ("db/fs-type", "fsfs\n"),
        ("db/current", "0 1 1 1\n"),
        ("db/uuid", "00000000-0000-0000-0000-000000000000\n"),
    ):
        with open(os.path.join(path, *rel.split("/")), "w", encoding="ascii") as fh:
            fh.write(text)


def expect_error(action, needle: str) -> str:
    try:
        action()
    except vs.VsError as exc:
        text = str(exc)
        ERROR_TEXTS.append(text)
        check("拒绝时给中文错误（含「" + needle + "」）", needle in text, text)
        return text
    except Exception as exc:  # noqa: BLE001 - a non-VsError leak is itself a failure
        ERROR_TEXTS.append(str(exc))
        check("拒绝时抛 VsError 而不是原始异常", False, type(exc).__name__ + ": " + str(exc))
        return str(exc)
    check("拒绝时抛 VsError（没有静默成功）", False, "未抛异常")
    return ""


def repo_present(name: str) -> bool:
    return vs.repo_exists(name)


try:
    # ---------------------------------------------------------------- 主场景 --
    make_repo("lab-orig")
    result = vs.rename_repo("lab-orig", "lab-renamed")
    check("控制台建的仓可以改名", repo_present("lab-renamed") and not repo_present("lab-orig"),
          result)
    check("改名走文件系统回退并带原因", result.get("method") == "fs" and bool(result.get("reason")),
          result)

    # ------------------------------------------------------------ 拒绝场景 --
    make_repo("lab-dup-src")
    make_repo("lab-dup-dst")
    text = expect_error(lambda: vs.rename_repo("lab-dup-src", "lab-dup-dst"), "目标已存在")
    check("同名目标拒绝且两边都保留",
          repo_present("lab-dup-src") and repo_present("lab-dup-dst"), text)

    expect_error(lambda: vs.rename_repo("lab-does-not-exist", "lab-anywhere"), "仓库不存在")

    make_repo("lab-tx")
    txn = os.path.join(vs.repo_path("lab-tx"), "db", "transactions", "1.txn")
    with open(txn, "w", encoding="ascii") as fh:
        fh.write("unfinished\n")
    text = expect_error(lambda: vs.rename_repo("lab-tx", "lab-tx-renamed"), "事务")
    check("未完成事务时不改名（源保留、目标未创建）",
          repo_present("lab-tx") and not repo_present("lab-tx-renamed"), text)
    os.remove(txn)

    make_repo("lab-lock")
    lock = os.path.join(vs.repo_path("lab-lock"), "db", "active.lock")
    with open(lock, "w", encoding="ascii") as fh:
        fh.write("locked\n")
    text = expect_error(lambda: vs.rename_repo("lab-lock", "lab-lock-renamed"), "锁定")
    check("锁定文件时不改名（源保留、目标未创建）",
          repo_present("lab-lock") and not repo_present("lab-lock-renamed"), text)
    os.remove(lock)

    # ------------------------------------------- 原生 VisualSVN 路径保持不变 --
    make_repo("lab-native")
    # VisualSVN 自己会协调仓库句柄，cmdlet 路径不应被文件系统安全检查拦住。
    native_lock = os.path.join(vs.repo_path("lab-native"), "db", "server-holds.lock")
    with open(native_lock, "w", encoding="ascii") as fh:
        fh.write("x\n")
    real_available, real_ps = vs._visualsvn_available, vs._ps

    def fake_ps_cmdlet(script: str, timeout: int = 180) -> str:
        check("cmdlet 调用带 -Confirm:$false（否则非交互下必然失败）",
              "-Confirm:$false" in script, script)
        check("cmdlet 调用仍是 Rename-SvnRepository",
              "Rename-SvnRepository" in script and "lab-native" in script, script)
        os.rename(vs.repo_path("lab-native"), vs.repo_path("lab-native-ren"))
        return ""

    try:
        vs._visualsvn_available = lambda: True
        vs._ps = fake_ps_cmdlet
        result = vs.rename_repo("lab-native", "lab-native-ren")
    finally:
        vs._visualsvn_available, vs._ps = real_available, real_ps
    check("原生（VisualSVN 管理）仓改名仍走 cmdlet", result.get("method") == "visualsvn", result)
    check("原生路径改名成功", repo_present("lab-native-ren") and not repo_present("lab-native"))

    # cmdlet 报“找不到仓库”时才回退；其它错误（如占用/拒绝）必须中文报错且不改名。
    make_repo("lab-ps-notfound")
    make_repo("lab-ps-denied")

    def fake_ps_notfound(script: str, timeout: int = 180) -> str:
        raise vs.VsError(
            'Rename-SvnRepository : 找不到任何"Name"属性等于"lab-ps-notfound"'
            "的 PS_Svn_Repository 对象。 FullyQualifiedErrorId : "
            "CmdletizationQuery_NotFound_Name,Rename-SvnRepository")

    try:
        vs._visualsvn_available = lambda: True
        vs._ps = fake_ps_notfound
        result = vs.rename_repo("lab-ps-notfound", "lab-ps-notfound-ren")
    finally:
        vs._visualsvn_available, vs._ps = real_available, real_ps
    check("“VisualSVN 找不到该仓”时回退成功且记录原因",
          result.get("method") == "fs" and repo_present("lab-ps-notfound-ren"), result)

    def fake_ps_denied(script: str, timeout: int = 180) -> str:
        # Counts as "managed but not renameable" (lock/permission), not as
        # "VisualSVN does not know this repository" — must not fall back.
        raise vs.VsError("Rename-SvnRepository : Access is denied.")

    try:
        vs._visualsvn_available = lambda: True
        vs._ps = fake_ps_denied
        text = expect_error(lambda: vs.rename_repo("lab-ps-denied", "lab-ps-denied-ren"), "VisualSVN")
    finally:
        vs._visualsvn_available, vs._ps = real_available, real_ps
    check("cmdlet 其它错误不静默回退改名",
          repo_present("lab-ps-denied") and not repo_present("lab-ps-denied-ren"), text)

    # ------------------------------------------------------- 错误文案不泄露 --
    joined = "\n".join(ERROR_TEXTS)
    for marker in ("PS_Svn_Repository", "CmdletizationQuery", "Traceback", "Exception",
                   "Access is denied"):
        check("错误文案不出现英文内部标识：" + marker, marker not in joined)

    # ------------------------------------------------------- API 层与审计 ----
    # 开发宿主机可能没有装 Flask（应用只在验收机/生产运行）；此时跳过 API 段，
    # VM 上同一脚本会完整执行。
    try:
        import app as app_module  # noqa: E402
        import store  # noqa: E402
    except ImportError as exc:
        app_module = None
        store = None
        print(f"SKIP  API 层与审计：本机缺少运行依赖（{exc}）；在验收机上跑同一脚本即可覆盖")

    if app_module is not None:
        store.init()
        make_repo("lab-api")
        headers = {"X-Remote-User": "admin", "X-VSVN-Console": "1"}
        client = app_module.app.test_client()
        resp = client.post("/admin/api/repos/lab-api/rename",
                           json={"new_name": "lab-api-renamed"}, headers=headers)
        payload = resp.get_json() or {}
        check("API 改名返回 200 且指向新名",
              resp.status_code == 200 and payload.get("name") == "lab-api-renamed", payload)
        check("API 改名返回 method=fs", payload.get("method") == "fs", payload)
        check("API 改名后仓库目录已变",
              repo_present("lab-api-renamed") and not repo_present("lab-api"))
        with store.connect() as conn:
            row = conn.execute(
                "SELECT actor, target, detail FROM audit WHERE action='rename' "
                "ORDER BY id DESC LIMIT 1").fetchone()
        detail = (row["detail"] if row else "") or ""
        check("审计记录 rename_fallback=fs 与原因",
              bool(row) and "rename_fallback=fs" in detail and "reason=" in detail,
              (dict(row) if row else None))

        resp = client.post("/admin/api/repos/lab-missing/rename",
                           json={"new_name": "lab-missing-renamed"}, headers=headers)
        body = (resp.get_json() or {}).get("error") or (resp.get_json() or {}).get("message") or ""
        check("API 对不存在的仓返回中文错误且不泄露实现",
              resp.status_code >= 400 and "仓库不存在" in body and "PS_Svn_Repository" not in body,
              body)
        check("API 失败改名没有创建目标目录", not repo_present("lab-missing-renamed"))
finally:
    for base, _dirs, files in os.walk(ROOT):
        for name in files:
            try:
                os.chmod(os.path.join(base, name), 0o777)
            except OSError:
                pass
    shutil.rmtree(ROOT, ignore_errors=True)

print(f"\n{'FAILED: ' + ', '.join(FAILS) if FAILS else 'ALL PASSED'}")
sys.exit(1 if FAILS else 0)
