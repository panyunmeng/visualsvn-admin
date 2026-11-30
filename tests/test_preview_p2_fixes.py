"""预览 P2 修复回归（rc59）。

来自 4 视角验收视角 2 的真实问题：
1) Markdown 行内代码里的下划线被强调规则吃掉（`mbl_probe.py` → mblprobe.py）；
2) 0 字节 docx 被提示“解析失败/可能加密”；
3) .rar 预览显示“二进制”，与文件列表“压缩包”标签矛盾；
4) 深链预览不滚入视口（前端延迟 reveal，静态断言）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import preview  # noqa: E402

PASSED = 0
FAILED = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global PASSED, FAILED
    if ok:
        PASSED += 1
        print(f"PASS {name}")
    else:
        FAILED += 1
        print(f"FAIL {name} :: {detail}")


def main() -> int:
    app_js = (ROOT / "webui" / "admin" / "static" / "app.js").read_text(encoding="utf-8")

    # 1) 行内代码保护
    html = preview._inline_md("运行 `mbl_probe.py` 和 `bridge_driver` 查看结果")
    check("行内代码下划线不被强调规则吞掉", "mbl_probe.py" in html and "bridge_driver" in html, html)
    check("行内代码被包成 code 标签", '<code class="md-code">' in html, html)
    check("普通强调仍生效", "<em>" in preview._inline_md("这是 _强调_ 文本"),
          preview._inline_md("这是 _强调_ 文本"))
    check("行内代码里的星号不转强调",
          "<em>" not in preview._inline_md("`a*b*c` 保持原样"), preview._inline_md("`a*b*c` 保持原样"))

    # 2) 空文件/空容器提示
    frag, _meta = preview.body_fragment("office", b"", "docx", "empty.docx")
    check("0 字节 docx 提示“文件为空”", "文件为空" in frag and "解析失败" not in frag, frag)
    frag2, _ = preview.body_fragment("office", b"PK\x03\x04" + b"\x00" * 64, "docx", "shell.docx")
    check("空容器 docx 提示“内容为空”", "内容为空" in frag2 and "解析失败" not in frag2, frag2)

    # 3) 压缩格式归类
    check("rar 归入压缩包类别", preview._kind_of("rar") == "archive", preview._kind_of("rar"))
    check("7z/tar/gz 也归入压缩包",
          all(preview._kind_of(ext) == "archive" for ext in ("7z", "tar", "gz", "bz2", "xz")),
          [preview._kind_of(ext) for ext in ("7z", "tar", "gz", "bz2", "xz")])
    frag3, _ = preview.body_fragment("archive", b"Rar!\x1a\x07\x00" + b"\x00" * 32, "rar", "a.rar")
    check("非 ZIP 压缩包给出“不支持在线查看目录”而非二进制",
          "压缩格式暂不支持在线查看目录" in frag3, frag3)
    check("ZIP 仍能列清单", "共 " in preview.body_fragment(
        "archive", b"PK\x05\x06" + b"\x00" * 18, "zip", "a.zip")[0])

    # 4) 前端延迟 reveal
    check("深链/长文档预览有延迟滚入视口兜底",
          "400ms 后再检查一次" in app_js or "window.setTimeout(function () {" in app_js,
          "reveal timeout missing")

    print()
    print(f"{PASSED} passed, {FAILED} failed")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
