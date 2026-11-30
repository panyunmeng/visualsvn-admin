"""回归：中文仓库路径下 svnlook 调用的码页无关性（rc28）。

根因（验收机 DESKTOP-TEST01 实测）：VisualSVN 4.1.3 的 svnlook 把“继承的
控制台输出码页”当作 ANSI argv 的 native 编码。控制台输出码页为 65001
（`chcp 65001`、Windows Terminal UTF-8、或 `[Console]::OutputEncoding=UTF8`
——`tools/run-on-vm.ps1` 就是这种）时，CRT 交给子进程的仍是 CP936 argv，但
svnlook 按 65001 解释，中文仓路径 → `E720003: Can't open file ...`，输出中文
也退化成 `?`。修复见 `backend/svn_local.py`：用 CREATE_NO_WINDOW 让子进程
脱离控制台，回落到系统 ACP(936)，argv 与输出都稳定。

本测试分两段：
* 单测（不需要 SVN 工具）：`svn_local.run_svnlook` 必须传 CREATE_NO_WINDOW；
  中文仓路径失败时用 cwd 回退并写 warning；ASCII 路径不回退。
* 集成（验收机有 svnlook/svnadmin/svn）：临时目录里建“中文名”仓库，把控制台
  输出码页强制切到 65001（旧实现必然 E720003 的条件）后，验证 youngest、tree、
  整仓索引、中文文件名搜索、`vs._run_svnlook` 全部正常；ASCII 仓同样正常。

Run:  python tests\\test_svnlook_unicode.py
Exit: 0 = 全过；1 = 有失败。
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(tempfile.mkdtemp(prefix="vsadmin-svnlook-cp-"))
os.environ["VSVSN_REPOS_ROOT"] = str(ROOT / "repos")
os.environ["VSVSN_ADMIN_DATA"] = str(ROOT / "_data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(ROOT / "_templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
os.environ["VSVSN_DISABLE_FILE_INDEX_THREAD"] = "1"
for folder in ("repos", "_data", "_backup_db", "_templates"):
    (ROOT / folder).mkdir(parents=True, exist_ok=True)
(ROOT / "_data" / "bootstrap.json").write_text(
    '{"superadmins": ["admin"], "admins": [], "viewers": []}', encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

import config  # noqa: E402
import file_index  # noqa: E402
import store  # noqa: E402
import svn_local  # noqa: E402
import vs  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


def svn_tools() -> tuple[str, str, str] | None:
    tools = (os.path.join(config.VS_ROOT, "bin", "svnlook.exe"),
             os.path.join(config.VS_ROOT, "bin", "svnadmin.exe"),
             os.path.join(config.VS_ROOT, "bin", "svn.exe"))
    return tools if all(os.path.exists(item) for item in tools) else None


# ---------------------------------------------------------------- 单测 --
def test_helper_contract() -> None:
    real_run = svn_local.subprocess.run
    calls: list[tuple[list[str], dict]] = []

    def fake_run(command, **kwargs):
        calls.append((list(command), dict(kwargs)))
        return subprocess.CompletedProcess(command, 0, b"7\r\n", b"")

    svn_local.subprocess.run = fake_run
    try:
        svn_local.run_svnlook("svnlook.exe", ["youngest", r"D:\SVNRepo\agent_skill"])
    finally:
        svn_local.subprocess.run = real_run
    expected = svn_local.creationflags()
    check("svnlook 子进程带控制台无关标志（CREATE_NO_WINDOW）",
          bool(calls) and calls[0][1].get("creationflags") == expected
          and (os.name != "nt" or expected == svn_local.CREATE_NO_WINDOW),
          calls[0][1] if calls else "no call")
    check("Unicode 仓库路径按原样以参数传递（不经过 shell 拼接）",
          bool(calls) and calls[0][0][1:] == ["youngest", r"D:\SVNRepo\agent_skill"],
          calls[0][0] if calls else "no call")

    # cwd 回退：第一次失败、第二次成功，且必须写 warning 记录原因。
    cn_repo = ROOT / "repos" / "26218_DEM.GJ.GDJ206_SampleRailSaw1810EA"
    (cn_repo / "db").mkdir(parents=True, exist_ok=True)
    (cn_repo / "format").write_text("5\n", encoding="ascii")
    en_repo = ROOT / "repos" / "helper_ascii_repo"
    (en_repo / "db").mkdir(parents=True, exist_ok=True)
    (en_repo / "format").write_text("5\n", encoding="ascii")
    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    capture = Capture()
    logger = logging.getLogger("vsadmin.svn_local")
    logger.addHandler(capture)
    fallback_calls: list[tuple[list[str], dict]] = []

    def failing_then_ok(command, **kwargs):
        fallback_calls.append((list(command), dict(kwargs)))
        if len(fallback_calls) == 1:
            return subprocess.CompletedProcess(
                command, 1, b"",
                "svnlook: E720003: Can't open file '...\\format'".encode("utf-8"))
        return subprocess.CompletedProcess(command, 0, b"17\r\n", b"")

    svn_local.subprocess.run = failing_then_ok
    try:
        result = svn_local.run_svnlook("svnlook.exe", ["youngest", str(cn_repo)])
    finally:
        svn_local.subprocess.run = real_run
        logger.removeHandler(capture)
    check("中文仓路径首次失败：回退为 cwd=仓目录 + 参数 '.'",
          result.returncode == 0 and len(fallback_calls) == 2
          and fallback_calls[-1][1].get("cwd") == str(cn_repo)
          and fallback_calls[-1][0][-1] == ".", fallback_calls[-1:])
    check("回退写 warning 日志（原因不静默）",
          any("fallback" in text or "回退" in text for text in records), records)

    ascii_calls: list[tuple[list[str], dict]] = []

    def always_fail(command, **kwargs):
        ascii_calls.append((list(command), dict(kwargs)))
        return subprocess.CompletedProcess(command, 1, b"", b"E720003" + b"\x00")

    svn_local.subprocess.run = always_fail
    try:
        svn_local.run_svnlook("svnlook.exe", ["youngest", str(en_repo)])
    finally:
        svn_local.subprocess.run = real_run
    check("ASCII 仓库路径不做 cwd 回退（只调一次）", len(ascii_calls) == 1, ascii_calls)
    found = svn_local.find_repo_arg(["cat", "-r", "3", str(cn_repo), "/5.方案/x.pdf"])
    check("find_repo_arg 按 FSFS format 定位仓库参数（与子命令无关）",
          found is not None and found[0] == 3 and found[1] == str(cn_repo), found)


# -------------------------------------------------------------- 集成 --
def _console_output_cp() -> int:
    if os.name != "nt":
        return 0
    import ctypes

    return int(ctypes.windll.kernel32.GetConsoleOutputCP())


def _set_console_output_cp(codepage: int) -> bool:
    if os.name != "nt":
        return False
    import ctypes

    return bool(ctypes.windll.kernel32.SetConsoleOutputCP(codepage))


def _create_repo(folder: Path, svnadmin: str) -> None:
    """svnadmin 的 argv 也怕中文路径：先纯 ASCII 临时目录建仓，再由 Python 改名。"""
    import uuid

    staging = folder.parent / (".stage-" + uuid.uuid4().hex)
    subprocess.run([svnadmin, "create", str(staging)], check=True, capture_output=True)
    os.replace(str(staging), str(folder))


def _import_content(repo: Path, svn: str, work: Path) -> None:
    (work / "1.立项").mkdir(parents=True, exist_ok=True)
    (work / "1.立项" / "需求说明.md").write_text("hello", encoding="utf-8")
    (work / "bin").mkdir(parents=True, exist_ok=True)
    (work / "bin" / "firmware.hex").write_text("00", encoding="utf-8")
    subprocess.run([svn, "import", "--no-auth-cache", "-m", "init", str(work),
                    repo.resolve().as_uri()], check=True, capture_output=True)


def _svnlook_chain_checks(label: str, cn_name: str) -> None:
    """同一组 svnlook 调用链断言；label 标明当前控制台输出码页。"""
    try:
        youngest = file_index.repo_youngest(cn_name)
        ok, detail = youngest == 1, "youngest=%r" % (youngest,)
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, "旧实现在 UTF-8 控制台会抛 E720003：%r" % (exc,)
    check("%s：中文仓 youngest 可读" % label, ok, detail)

    try:
        tree = file_index.default_runner(
            ["tree", "--full-paths", file_index.vs_repo_path(cn_name)])
        ok, detail = ("需求说明.md" in tree and "?" not in tree
                      and "firmware.hex" in tree), tree.splitlines()[:4]
    except Exception as exc:  # noqa: BLE001
        ok, detail = False, "%r" % (exc,)
    check("%s：tree 正确输出中文路径（无 '?'）" % label, ok, detail)

    built = file_index.build_repo(cn_name, force=True)
    check("%s：中文仓整仓建索引成功" % label,
          built.get("status") == "indexed" and int(built.get("rows") or 0) >= 3, built)
    hits = file_index.search("需求")
    check("%s：中文文件名可搜索" % label,
          bool(hits.get("items")) and hits["items"][0]["path"].endswith("需求说明.md"),
          hits.get("items"))

    info = vs._run_svnlook(["info", "-r", "1", file_index.vs_repo_path(cn_name)])
    check("%s：vs._run_svnlook 可用（indexer/repo_info 路径）" % label,
          info.returncode == 0 and bool(info.stdout.strip()), info.stdout[:120])


def _fallback_output_shape(svnlook: str, cn_repo: Path) -> None:
    """cwd 回退（参数换成 '.'）时 `--full-paths` 仍是仓库根相对路径。"""
    flags = svn_local.creationflags()
    abs_out = subprocess.run([svnlook, "tree", "--full-paths", str(cn_repo)],
                             capture_output=True, creationflags=flags).stdout
    dot_out = subprocess.run([svnlook, "tree", "--full-paths", "."],
                             cwd=str(cn_repo), capture_output=True,
                             creationflags=flags).stdout
    paths = {row["path"] for row in file_index.parse_tree(
        svn_local.decode_output(dot_out), "cn", 1)}
    check("cwd 回退输出与绝对路径逐字节一致（--full-paths 语义不变）",
          bool(abs_out) and abs_out == dot_out,
          {"abs": abs_out[:80], "dot": dot_out[:80]})
    check("cwd 回退输出可解析为仓库根相对路径（/1.立项/需求说明.md）",
          "/1.立项/需求说明.md" in paths, sorted(paths)[:6])


def test_real_svnlook_console_independent() -> None:
    tools = svn_tools()
    if not tools:
        check("真实 svnlook 集成（工具缺失，SKIP）", True,
              "svnlook/svnadmin/svn 不存在：%s" % config.VS_ROOT)
        return
    svnlook, svnadmin, svn = tools
    cn_name = "26218_DEM.GJ.GDJ206_SampleRailSaw1810EA"
    repos = Path(config.REPOS_ROOT)
    cn_repo = repos / cn_name
    en_repo = repos / "agent_skill"
    import shutil

    for folder in (cn_repo, en_repo):
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
    _create_repo(cn_repo, svnadmin)
    _create_repo(en_repo, svnadmin)
    _import_content(cn_repo, svn, ROOT / "work-cn")
    _import_content(en_repo, svn, ROOT / "work-en")

    previous_cp = _console_output_cp()
    pages: list[int] = []
    if previous_cp:
        for codepage in (936, 65001):
            if _set_console_output_cp(codepage):
                pages.append(codepage)
    try:
        if not pages:
            check("控制台码页切换（无控制台句柄，SKIP）", True,
                  "GetConsoleOutputCP=0：只验证默认环境")
            _svnlook_chain_checks("默认环境", cn_name)
        for codepage in pages:
            _set_console_output_cp(codepage)
            _svnlook_chain_checks("控制台码页%d" % codepage, cn_name)
            if codepage == 65001:
                raw = subprocess.run([svnlook, "youngest", str(cn_repo)],
                                     capture_output=True)
                check("对照：裸 subprocess 在 65001 下失败（证明触发条件真实）",
                      raw.returncode != 0,
                      "exit=%d stderr=%r（系统 ACP=65001 时此条不成立，属环境差异）"
                      % (raw.returncode, raw.stderr[:120]))
        _fallback_output_shape(svnlook, cn_repo)
        en_youngest = file_index.repo_youngest("agent_skill")
        check("对照：ASCII 仓同样正常", en_youngest == 1, en_youngest)
    finally:
        if previous_cp:
            _set_console_output_cp(previous_cp)


def main() -> int:
    store.init()
    test_helper_contract()
    test_real_svnlook_console_independent()
    import shutil

    shutil.rmtree(ROOT, ignore_errors=True)
    failed = [name for name, ok, _detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS  " if ok else "FAIL  ") + name
              + (("  [" + str(detail)[:260] + "]") if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
