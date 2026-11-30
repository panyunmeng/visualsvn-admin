"""v84 预览/下载/差异页修复的回归测试（纯临时目录，不依赖控制台）。

覆盖这一版修过、但当时只用临时脚本验证过的后端行为：

* 24MB 上限只作用于需要服务端解析的类型：大 PDF/图片仍是 pdf/image，
  大 Office/文本仍是 too_large；
* 独立预览页对大 PDF 仍给“打开 PDF”阅读器入口；
* 中文目录 zip 的 ASCII 回退名不再是裸 `.zip`；
* 二进制文档差异页给中文说明与下载入口，文本差异页保持原样。

Run:  python tests\\test_preview_regressions.py
Exit: 0 = 全过，1 = 有失败。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_tmp = Path(tempfile.mkdtemp(prefix="vsadmin-preview-reg-"))
for folder in ("data", "repos", "templates"):
    (_tmp / folder).mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_ADMIN_DATA"] = str(_tmp / "data")
os.environ["VSVSN_BACKUP_DB_DIR"] = str(ROOT / "_backup_db")
(ROOT / "_backup_db").mkdir(parents=True, exist_ok=True)
os.environ["VSVSN_REPOS_ROOT"] = str(_tmp / "repos")
os.environ["VSVSN_TEMPLATE_DIRS"] = str(_tmp / "templates")
os.environ["VSVSN_DIRECT_MODE"] = "1"
os.environ.pop("VSVSN_ROOT", None)

import preview  # noqa: E402
import app  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), str(detail)[:400]))


BIG = b"x" * (preview.MAX_PREVIEW_BYTES + 1)
SMALL_PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"


def main() -> int:
    # ---- 大小阈值只针对需要解析的类型 -----------------------------------
    check("大 PDF 仍按 PDF 预览", preview.classify("pdf", BIG) == "pdf", preview.classify("pdf", BIG))
    check("大图片仍按图片预览", preview.classify("png", BIG) == "image", preview.classify("png", BIG))
    check("大 Word 走大文件降级", preview.classify("docx", BIG) == "too_large", preview.classify("docx", BIG))
    check("大文本走大文件降级", preview.classify("log", BIG) == "too_large", preview.classify("log", BIG))
    check("大压缩包走大文件降级", preview.classify("zip", BIG) == "too_large", preview.classify("zip", BIG))

    page = preview.preview_page("repo", "/标准.pdf", BIG, "最新")
    check("大 PDF 预览页仍有阅读器入口", "打开 PDF" in page and "大文件" not in page,
          page[:200])
    page_small = preview.preview_page("repo", "/小.pdf", SMALL_PDF, "最新")
    check("小 PDF 预览页正常", "打开 PDF" in page_small)

    # ---- 中文名的 ASCII 回退文件名 ---------------------------------------
    header = app._download_headers("东立博世审厂内容.zip")["Content-Disposition"]
    check("纯中文 zip 回退名不再是裸 .zip", 'filename="download.zip"' in header, header)
    decoded = unquote(header.split("filename*=UTF-8''")[-1])
    check("filename* 仍是正确中文名", decoded == "东立博世审厂内容.zip", decoded)
    header2 = app._download_headers("1.2客户需求规格书.xlsx")["Content-Disposition"]
    check("带数字前缀的中文名保留回退", 'filename="1.2.xlsx"' in header2, header2)
    header3 = app._download_headers("demo-app.dump")["Content-Disposition"]
    check("纯 ASCII 名不受影响", 'filename="demo-app.dump"' in header3, header3)

    # ---- 二进制文档差异页中文化 ------------------------------------------
    binary = "Index: /a.docx\nCannot display: file marked as a binary type.\n"
    diff = app._diff_page("repo", "/安装说明.docx", 25, binary, False)
    check("二进制差异给中文说明", "无法逐行比较" in diff, diff[:200])
    check("二进制差异给下载入口", "下载该版本" in diff and "rev=25" in diff)
    check("二进制差异英文原文收进技术详情", "技术详情" in diff and "Cannot display" in diff)
    text_diff = app._diff_page("repo", "/a.c", 5, "@@ -1 +1 @@\n-old\n+new\n", False)
    check("文本差异页保持原样", "line add" in text_diff and "无法逐行比较" not in text_diff)
    check("文本差异页没有技术详情块", "技术详情" not in text_diff)

    failed = [(name, detail) for name, ok, detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + ((("  [" + detail + "]")) if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
