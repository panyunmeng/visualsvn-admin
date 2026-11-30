"""Unit tests for the repository file preview renderer (pure stdlib).

Run:  python tests\\test_preview_render.py
Exit: 0 = all checks passed, 1 = at least one failure.
"""
from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

import preview  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))


def main() -> int:
    # ---- decoding ------------------------------------------------------
    check("UTF-8 中文解码", preview.decode_text("软件设计".encode("utf-8"))[0] == "软件设计")
    gbk_text, gbk_enc = preview.decode_text("软件设计".encode("gb18030"))
    check("GB18030 旧文档解码", gbk_text == "软件设计" and gbk_enc == "gb18030", gbk_enc)
    bom = preview.decode_text(b"\xef\xbb\xbfhello")
    check("UTF-8 BOM", bom == ("hello", "utf-8-sig"), str(bom))
    utf16 = preview.decode_text("中文".encode("utf-16"))
    check("UTF-16 BOM", utf16[0] == "中文", str(utf16))

    # ---- classification -------------------------------------------------
    check("PNG 归类图片", preview.classify("png", b"\x89PNG\r\n") == "image")
    check("PDF 归类 pdf", preview.classify("pdf", b"%PDF-1.7") == "pdf")
    check("DOCX 归类 office", preview.classify("docx", b"PK\x03\x04") == "office")
    check("DOC 归类 unsupported", preview.classify("doc", b"\xd0\xcf\x11\xe0") == "unsupported")
    check("未知文本归类 code", preview.classify("abc", b"hello world\n") == "code")
    check("未知二进制归类 binary", preview.classify("bin", b"\x00\x01\x02") == "binary")
    check("超大类归 too_large", preview.classify("log", b"x" * (preview.MAX_PREVIEW_BYTES + 1)) == "too_large")
    check("二进制嗅探", preview.looks_binary(b"a\x00b") and not preview.looks_binary(b"plain text"))

    # ---- text/csv ------------------------------------------------------
    csv_html, csv_meta = preview.render_text_fragment("name,qty\n螺丝,3\n", "csv")
    check("CSV 表头 th", "<thead>" in csv_html and "<th>螺丝" not in csv_html and "螺丝" in csv_html)
    check("CSV 行号", 'class="row-no"' in csv_html and csv_meta.get("rows") == 2, str(csv_meta))

    # ---- code + XSS ----------------------------------------------------
    code, meta = preview.render_text_fragment('if (x < 1) { s = "<script>alert(1)</script>"; }\n', "js")
    check("代码行容器", '<span class="cl">' in code, code[:120])
    check("代码关键字着色", 'class="t-k"' in code, "")
    check("代码 XSS 转义", "<script>alert" not in code and "&lt;script&gt;" in code)

    # ---- markdown ------------------------------------------------------
    md = preview.render_markdown(
        "# 标题\n\n**加粗** 和 `code`，[链接](https://example.com)。\n\n"
        "- 项目一\n- 项目二\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n\n"
        "```python\ndef f():\n    return 1\n```\n\n<script>alert(1)</script>\n"
    )
    check("Markdown 标题", "<h2>标题</h2>" in md)
    check("Markdown 加粗/行内代码", "<strong>加粗</strong>" in md and "md-code" in md)
    check("Markdown 外链", 'href="https://example.com"' in md and 'rel="noopener noreferrer"' in md)
    check("Markdown 列表", "<ul" in md and "<li>" in md)
    check("Markdown 表格", "<table" in md and "<th>A</th>" in md)
    check("Markdown 代码块高亮", '<pre class="code md-pre">' in md and "t-k" in md)
    check("Markdown XSS 转义", "<script>alert" not in md and "&lt;script&gt;" in md)
    md_js = preview.render_markdown("[x](javascript:alert(1))")
    check("Markdown javascript: 链接被丢弃", "javascript:" not in md_js, md_js)

    # ---- archive -------------------------------------------------------
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("docs/readme.txt", b"hello")
        archive.writestr("src/main.c", b"int main(void){return 0;}")
    archive_html, archive_meta = preview.render_archive(buffer.getvalue(), "zip")
    check("ZIP 条目清单", "docs/readme.txt" in archive_html and "src/main.c" in archive_html)
    check("ZIP 条目数", archive_meta.get("entries") == 2, str(archive_meta))
    rar_html, _ = preview.render_archive(b"Rar!\x1a\x07\x00", "rar")
    check("RAR 提示不支持目录", "暂不支持" in rar_html)

    # ---- fragments -----------------------------------------------------
    office_html, _ = preview.body_fragment("office", b"not-a-zip", "docx")
    check("损坏 Office 给出提示", office_html is not None and "notice" in office_html)
    binary_html, _ = preview.body_fragment("binary", b"\x00\x01", "bin")
    check("二进制 no fragment", binary_html is None)

    # ---- standalone page ----------------------------------------------
    page = preview.preview_page("demo-app", "/trunk/README.md", "# Hello".encode(), "3")
    check("页面含标题/仓库", "README.md" in page and "demo-app" in page)
    check("页面下载链接带 rev", "download?path=%2Ftrunk%2FREADME.md&rev=3" in page)
    check("页面原始链接带 rev", "raw?path=%2Ftrunk%2FREADME.md&rev=3" in page)
    check("页面编码声明", '<meta charset="utf-8">' in page)
    pdf_page = preview.preview_page("demo-app", "/doc/spec.pdf", b"%PDF-1.4", "HEAD")
    check("PDF 页面不再内嵌 iframe（Apache XFO 会拦）", "pdf-frame" not in pdf_page and "<iframe" not in pdf_page)
    check("PDF 页面给出阅读器入口", "打开 PDF" in pdf_page and "raw?path=%2Fdoc%2Fspec.pdf" in pdf_page)
    check("PDF 直开地址带 FitH", preview.pdf_href("/doc/spec.pdf").endswith("#view=FitH"))
    check("PDF 直开地址带 rev", "&rev=7" in preview.pdf_href("/doc/spec.pdf", "7"))
    pdf_rev = preview.preview_page("demo-app", "/doc/spec.pdf", b"%PDF-1.4", "7")
    check("PDF 指定版本链接", "raw?path=%2Fdoc%2Fspec.pdf&rev=7" in pdf_rev)
    image_page = preview.preview_page("demo-app", "/img/a.png", b"\x89PNG", "2")
    check("图片页面 img 标签", "image-wrap" in image_page and "raw?path=%2Fimg%2Fa.png&rev=2" in image_page)
    binary_page = preview.preview_page("demo-app", "/bin/a.bin", b"\x00\x01\x02", "1")
    check("二进制页面提示", "二进制文件" in binary_page and "下载文件" in binary_page)
    xss_page = preview.preview_page("demo-app", "/x.txt", b"<script>alert(1)</script>", "1")
    check("页面文本 XSS 转义", "<script>alert(1)</script>" not in xss_page and "&lt;script&gt;" in xss_page)

    # ---- truncation ----------------------------------------------------
    big, truncated, reason = preview.truncate_text("a\n" * (preview.MAX_TEXT_LINES + 10))
    check("超长文本截断", truncated and len(big.split("\n")) <= preview.MAX_TEXT_LINES and reason)
    big_chars, truncated_chars, _ = preview.truncate_text("x" * (preview.MAX_TEXT_CHARS + 100))
    check("超大字符截断", truncated_chars and len(big_chars) == preview.MAX_TEXT_CHARS)

    failed = [(name, detail) for name, ok, detail in CHECKS if not ok]
    for name, ok, detail in CHECKS:
        print(("PASS " if ok else "FAIL ") + name + ((" — " + detail) if detail and not ok else ""))
    print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
