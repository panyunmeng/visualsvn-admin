"""Repository file preview: decoding, syntax highlighting, Markdown, archives.

The console answers every file click with one of two artifacts:

* ``preview`` — a standalone HTML page (new tab) with its own header, download
  and "back to repository" actions;
* ``preview-fragment`` — the same body fragment as JSON, injected into the SPA
  preview pane (the SPA CSP forbids frames, so no iframe is used).

Both paths share the rendering helpers in this module. Everything is pure
stdlib: the production console ships without Pygments/LibreOffice. All file
content is HTML-escaped here; rendered fragments never contain ``<script>``.
"""
from __future__ import annotations

import base64
import csv
import html
import io
import mimetypes
import os
import re
import zipfile

import office_preview

try:  # highlight.py is part of the console; keep preview usable if it is missing.
    import highlight
except Exception:  # pragma: no cover - defensive only
    highlight = None  # type: ignore[assignment]


# ------------------------------------------------------------------ formats --
IMAGE_EXT = {"png", "jpg", "jpeg", "gif", "webp", "bmp", "ico", "svg", "avif"}
AUDIO_EXT = {"mp3", "wav", "ogg", "oga", "m4a", "aac", "flac"}
VIDEO_EXT = {"mp4", "webm", "ogv", "mov", "m4v"}
ARCHIVE_EXT = {"zip", "jar", "war", "ear", "apk", "whl", "nupkg", "xpi", "vsix",
                "rar", "7z", "tar", "gz", "bz2", "xz", "tgz"}
OFFICE_EXT = {"docx", "xlsx", "pptx", "odt", "ods", "odp"}
LEGACY_OFFICE_EXT = {"doc", "xls", "ppt"}
PDF_EXT = {"pdf"}

# Text/code extensions that are always safe to read as text.
TEXT_EXT = {
    "txt", "log", "md", "markdown", "mdx", "rst", "csv", "tsv", "json", "jsonc",
    "json5", "xml", "xsd", "xsl", "xslt", "svg", "yaml", "yml", "ini", "conf",
    "cfg", "toml", "properties", "env", "editorconfig", "gitignore", "gitattributes",
    "py", "pyw", "pyi", "js", "mjs", "cjs", "ts", "tsx", "jsx", "vue", "svelte",
    "css", "scss", "less", "html", "htm", "xhtml", "sql", "sh", "bash", "zsh",
    "bat", "cmd", "ps1", "psm1", "psd1", "java", "kt", "kts", "c", "h", "cc",
    "cpp", "cxx", "hpp", "hh", "hxx", "m", "mm", "cs", "go", "rs", "php", "rb",
    "pl", "pm", "lua", "r", "rmd", "swift", "scala", "dart", "vb", "asm", "s",
    "ld", "lds", "map", "hex", "srec", "ihex", "patch", "diff", "cmake", "mk",
    "makefile", "gradle", "sln", "vcxproj", "uvprojx", "ewp", "ioc", "proto",
    "graphql", "gql", "tex", "bib", "cfg", "tcl", "vim", "dockerfile", "editorconfig",
}

# Extensions where a "binary" sniff would still be wrong (hex/map are text).
MAX_PREVIEW_BYTES = 24 * 1024 * 1024      # hard stop for formats the server parses
MAX_TEXT_CHARS = 1_500_000                # ~3 MB UTF-8, keeps the page usable
MAX_TEXT_LINES = 40_000
MAX_CSV_ROWS = 500
MAX_CSV_COLS = 60
MAX_ARCHIVE_ENTRIES = 800

# Human labels for the preview header.
KIND_LABELS = {
    "code": "代码",
    "text": "文本",
    "markdown": "Markdown",
    "csv": "表格数据",
    "image": "图片",
    "pdf": "PDF",
    "office": "办公文档",
    "audio": "音频",
    "video": "视频",
    "archive": "压缩包",
    "binary": "二进制",
    "too_large": "大文件",
    "unsupported": "不支持的格式",
}


def file_ext(path: str) -> str:
    name = os.path.basename(path or "")
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def _kind_of(ext: str) -> str:
    if ext in IMAGE_EXT:
        return "image"
    if ext in PDF_EXT:
        return "pdf"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in VIDEO_EXT:
        return "video"
    if ext in OFFICE_EXT:
        return "office"
    if ext in LEGACY_OFFICE_EXT:
        return "unsupported"
    if ext in ARCHIVE_EXT:
        return "archive"
    return ""


# ------------------------------------------------------------------ decoding --
_BOMS = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe\x00\x00", "utf-32-le"),
    (b"\x00\x00\xfe\xff", "utf-32-be"),
    (b"\xff\xfe", "utf-16-le"),
    (b"\xfe\xff", "utf-16-be"),
)


def decode_text(data: bytes) -> tuple[str, str]:
    """Decode file bytes like a human would expect on a Chinese Windows box.

    UTF-8 first (most code), then BOM-marked UTF-16/32, then GB18030 (legacy
    Chinese documents). Returns ``(text, encoding_label)``.
    """
    raw = bytes(data or b"")
    if not raw:
        return "", "utf-8"
    for bom, encoding in _BOMS:
        if raw.startswith(bom):
            try:
                text = raw.decode(encoding)
            except UnicodeDecodeError:
                break
            return (text[1:] if text.startswith("\ufeff") else text), encoding
    for encoding in ("utf-8", "gb18030"):
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    # Last resort: keep the bytes readable instead of failing the whole preview.
    return raw.decode("utf-8", "replace"), "utf-8/replace"


def looks_binary(data: bytes) -> bool:
    """Heuristic: NUL byte or a high share of control characters."""
    sample = bytes(data[:8192])
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    controls = sum(1 for byte in sample if byte < 9 or 13 < byte < 32)
    return controls / len(sample) > 0.10


def truncate_text(text: str) -> tuple[str, bool, str]:
    """Bound the payload; returns ``(text, truncated, reason)``."""
    reason = ""
    truncated = False
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
        truncated = True
        reason = "内容较大，仅显示前 %d 万个字符" % (MAX_TEXT_CHARS // 10000)
    lines = text.count("\n") + 1
    if lines > MAX_TEXT_LINES:
        text = "\n".join(text.split("\n")[:MAX_TEXT_LINES])
        truncated = True
        reason = "行数较多，仅显示前 %d 行" % MAX_TEXT_LINES
    return text, truncated, reason


# ---------------------------------------------------------------- markdown --
_MD_ESCAPABLE = re.compile(r"([\\`*_{}\[\]()#+\-.!|>])")


_MD_CODE_TOKEN = "\x00MDCODE%d\x00"


def _inline_md(text: str) -> str:
    """Render inline Markdown. Input is raw file text; it is escaped here first.

    行内代码先抽成占位符再跑强调/链接正则，最后还原：否则 ``mbl_probe.py`` 里的下划线
    会被 `_..._` 强调规则吃掉，技术文档里的标识符会显示成 mblprobe.py。
    """
    out = html.escape(text)
    codes: list[str] = []

    def stash(match: re.Match) -> str:
        codes.append(match.group(1))
        return _MD_CODE_TOKEN % (len(codes) - 1)

    out = re.sub(r"`([^`]+)`", stash, out)
    out = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", out)
    out = re.sub(r"__([^_]+)__", r"<strong>\1</strong>", out)
    out = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", out)
    out = re.sub(r"(?<!_)_([^_\n]+)_(?!_)", r"<em>\1</em>", out)
    out = re.sub(r"~~([^~]+)~~", r"<del>\1</del>", out)
    def link(match: re.Match) -> str:
        label = match.group(1)
        url = html.unescape(match.group(2)).strip()
        if not re.match(r"^(https?://|mailto:|ftp://)", url, re.I):
            return label
        safe = html.escape(url, quote=True)
        return '<a href="' + safe + '" target="_blank" rel="noopener noreferrer">' + label + "</a>"
    out = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", link, out)
    out = re.sub("\x00MDCODE(\\d+)\x00",
                 lambda m: '<code class="md-code">' + codes[int(m.group(1))] + "</code>", out)
    out = re.sub(r"(?<![\"'=])(https?://[^\s<>()]+)",
                 lambda m: '<a href="' + html.escape(html.unescape(m.group(1)), quote=True) +
                           '" target="_blank" rel="noopener noreferrer">' + m.group(1) + "</a>", out)
    return out


def render_markdown(text: str) -> str:
    """A small, safe Markdown renderer (headings/lists/code/tables/links)."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    in_code = False
    code_lang = ""
    code_buf: list[str] = []
    list_stack: list[str] = []   # 'ul' / 'ol'
    in_quote = False
    paragraph: list[str] = []

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            joined = " ".join(item.strip() for item in paragraph)
            out.append("<p>" + _inline_md(joined) + "</p>")
            paragraph = []

    def close_lists() -> None:
        while list_stack:
            out.append("</" + list_stack.pop() + ">")

    def close_quote() -> None:
        nonlocal in_quote
        if in_quote:
            out.append("</blockquote>")
            in_quote = False

    index = 0
    while index < len(lines):
        raw = lines[index]
        line = raw.rstrip()
        fence = re.match(r"^\s*```+\s*([\w+#-]*)\s*$", line)
        if fence:
            if in_code:
                code = "\n".join(code_buf)
                lang = code_lang
                if highlight is not None and lang:
                    lang_id = highlight.detect_language(lang, "snippet." + lang)
                    body = highlight.highlight(code, lang_id)
                elif highlight is not None:
                    body = highlight.highlight(code, "text")
                else:
                    body = html.escape(code)
                out.append('<pre class="code md-pre"><code>' + body + "</code></pre>")
                in_code = False
                code_buf = []
                code_lang = ""
            else:
                flush_paragraph()
                close_lists()
                close_quote()
                in_code = True
                code_lang = fence.group(1).lower()
            index += 1
            continue
        if in_code:
            code_buf.append(raw)
            index += 1
            continue
        if not line.strip():
            flush_paragraph()
            index += 1
            if index < len(lines) and not lines[index].strip():
                close_lists()
                close_quote()
            continue
        heading = re.match(r"^(#{1,6})\s+(.*)$", line)
        if heading:
            flush_paragraph()
            close_lists()
            close_quote()
            level = min(4, len(heading.group(1)) + 1)
            out.append("<h%d>" % level + _inline_md(heading.group(2).strip()) + "</h%d>" % level)
            index += 1
            continue
        if re.match(r"^\s*([-*_])\1{2,}\s*$", line):
            flush_paragraph()
            close_lists()
            out.append('<hr class="md-hr">')
            index += 1
            continue
        if line.lstrip().startswith(">"):
            flush_paragraph()
            close_lists()
            if not in_quote:
                out.append('<blockquote class="md-quote">')
                in_quote = True
            out.append("<p>" + _inline_md(line.lstrip()[1:].strip()) + "</p>")
            index += 1
            continue
        table_match = re.match(r"^\s*\|.*\|\s*$", line)
        if table_match and index + 1 < len(lines) and re.match(r"^\s*\|?[\s:|-]+\|[\s:|-]*$", lines[index + 1]):
            flush_paragraph()
            close_lists()
            close_quote()
            header_cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            index += 2
            body_rows = []
            while index < len(lines) and re.match(r"^\s*\|.*\|\s*$", lines[index]):
                cells = [cell.strip() for cell in lines[index].strip().strip("|").split("|")]
                body_rows.append(cells)
                index += 1
            out.append('<table class="doc-table md-table"><thead><tr>' +
                       "".join("<th>" + _inline_md(cell) + "</th>" for cell in header_cells) +
                       "</tr></thead><tbody>" +
                       "".join("<tr>" + "".join("<td>" + _inline_md(cell) + "</td>" for cell in cells) + "</tr>"
                               for cells in body_rows) +
                       "</tbody></table>")
            continue
        item = re.match(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$", line)
        if item:
            flush_paragraph()
            close_quote()
            kind = "ol" if item.group(2)[0].isdigit() else "ul"
            depth = len(item.group(1).expandtabs(4)) // 2
            depth = min(depth, 3)
            while len(list_stack) > depth + 1:
                out.append("</" + list_stack.pop() + ">")
            if len(list_stack) == depth + 1 and list_stack[-1] != kind:
                out.append("</" + list_stack.pop() + ">")
            if len(list_stack) < depth + 1:
                out.append("<" + kind + " class=\"md-list\">")
                list_stack.append(kind)
            content = item.group(3).strip()
            task = re.match(r"^\[([ xX])\]\s*(.*)$", content)
            if task:
                checked = " checked" if task.group(1).lower() == "x" else ""
                content = '<input type="checkbox" class="md-task" disabled' + checked + "> " + html.escape(task.group(2))
            else:
                content = _inline_md(content)
            out.append("<li>" + content + "</li>")
            index += 1
            continue
        flush_paragraph()
        paragraph.append(line)
        index += 1

    if in_code:
        code = "\n".join(code_buf)
        out.append('<pre class="code md-pre"><code>' + html.escape(code) + "</code></pre>")
    flush_paragraph()
    close_lists()
    close_quote()
    return '<div class="md-body">' + "".join(out) + "</div>"


# ------------------------------------------------------------------- tables --
def _sniff_delimiter(text: str, fallback: str = ",") -> str:
    sample = text[:8192]
    best, best_score = fallback, -1
    for delimiter in (",", ";", "\t", "|"):
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=delimiter)
            score = sample.count(dialect.delimiter)
        except csv.Error:
            continue
        if score > best_score:
            best, best_score = delimiter, score
    return best


def render_csv(text: str, ext: str) -> tuple[str, dict]:
    delimiter = "\t" if ext == "tsv" else _sniff_delimiter(text)
    rows: list[list[str]] = []
    try:
        for index, row in enumerate(csv.reader(io.StringIO(text), delimiter=delimiter)):
            if index >= MAX_CSV_ROWS:
                break
            rows.append(row[:MAX_CSV_COLS])
    except csv.Error:
        return '<pre class="code plain-code">' + html.escape(text) + "</pre>", {"rows": 0}
    if not rows:
        return '<p class="muted">空文件</p>', {"rows": 0}
    head = rows[0]
    width = max(len(row) for row in rows)
    out = ['<div class="csv-view"><table class="doc-table csv-table"><thead><tr><th class="row-no"></th>']
    out += ["<th>" + html.escape(str(cell)) + "</th>" for cell in head]
    out += ["<th></th>"] * max(0, width - len(head))
    out.append("</tr></thead><tbody>")
    for offset, row in enumerate(rows[1:], start=2):
        out.append('<tr><th class="row-no">' + str(offset) + "</th>")
        out += ["<td>" + html.escape(str(cell)) + "</td>" for cell in row]
        out += ["<td></td>"] * max(0, width - len(row))
        out.append("</tr>")
    out.append("</tbody></table></div>")
    if len(rows) >= MAX_CSV_ROWS:
        out.append('<div class="notice">仅显示前 %d 行。</div>' % MAX_CSV_ROWS)
    return "".join(out), {"rows": len(rows), "cols": width}


# ----------------------------------------------------------------- archives --
def _human_size(num: int) -> str:
    value = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return ("%d %s" % (round(value), unit)) if unit == "B" else ("%.1f %s" % (value, unit))
        value /= 1024
    return "%.1f TB" % value


def render_archive(data: bytes, ext: str) -> tuple[str, dict]:
    if ext == "gz" or data[:2] == b"\x1f\x8b":
        return ('<div class="archive-view"><p class="notice">GZip 压缩文件，预览不展开内容，请下载后查看。</p></div>',
                {"entries": 0})
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        return ('<div class="archive-view"><div class="notice">该压缩格式暂不支持在线查看目录，请下载后查看。</div></div>',
                {"entries": 0})
    entries = archive.infolist()
    total = len(entries)
    rows = []
    for info in entries[:MAX_ARCHIVE_ENTRIES]:
        name = info.filename
        is_dir = name.endswith("/")
        size = "" if is_dir else _human_size(info.file_size)
        rows.append('<tr><td class="mono break-all">' + html.escape(name) + "</td><td>" + size + "</td></tr>")
    out = ['<div class="archive-view"><div class="archive-summary">共 ' + str(total) +
           ' 个条目 · 在线仅列出清单，不展开压缩包</div>' +
           '<table class="doc-table"><thead><tr><th>名称</th><th>大小</th></tr></thead><tbody>' +
           "".join(rows) + "</tbody></table>"]
    if total > MAX_ARCHIVE_ENTRIES:
        out.append('<div class="notice">仅显示前 %d 个条目。</div>' % MAX_ARCHIVE_ENTRIES)
    out.append("</div>")
    return "".join(out), {"entries": total}


# ---------------------------------------------------------------- fragments --
def render_text_fragment(text: str, ext: str, filename: str = "") -> tuple[str, dict]:
    """Render a text-like file. Returns ``(html, meta)`` with no external URLs."""
    extra: dict = {"encoding": ""}
    lines = text.count("\n") + 1
    meta: dict = {"lines": lines}
    if ext in ("csv", "tsv"):
        fragment, csv_meta = render_csv(text, ext)
        meta.update(csv_meta)
        meta["language"] = "CSV"
        return fragment, meta
    if ext in ("md", "markdown", "mdx", "rst"):
        return render_markdown(text), {"language": "Markdown", "lines": lines}
    language = highlight.detect_language(ext, filename) if highlight is not None else "text"
    if language == "diff":
        fragment = _render_diff(text)
        return fragment, {"language": "Diff", "lines": lines}
    if language == "text":
        body = html.escape(text)
    else:
        body = highlight.highlight(text, language)
    label = highlight.language_label(language) if highlight is not None else "纯文本"
    fragment = (
        '<div class="code-view">'
        '<input type="checkbox" id="code-wrap" class="code-wrap-cb" hidden>'
        '<div class="code-toolbar"><span class="lang-badge">' + html.escape(label) + "</span>" +
        '<span class="code-meta">' + str(lines) + " 行</span>" +
        '<label class="wrap-btn" for="code-wrap">自动换行</label></div>'
        '<div class="code-scroll"><pre class="code"><code>' + body + "</code></pre></div>"
        "</div>"
    )
    meta["language"] = label
    return fragment, meta


def _render_diff(text: str) -> str:
    rows = []
    for line in text.replace("\r\n", "\n").split("\n"):
        cls = ""
        if line.startswith(("+++", "---")):
            cls = " is-meta"
        elif line.startswith("@@"):
            cls = " is-hunk"
        elif line.startswith("+"):
            cls = " is-add"
        elif line.startswith("-"):
            cls = " is-del"
        rows.append('<span class="diff-line' + cls + '">' + html.escape(line) + "</span>")
    return '<div class="code-view diff-view"><div class="code-scroll"><pre class="code diff">' + "".join(rows) + "</pre></div></div>"


def is_text_extension(ext: str) -> bool:
    return ext in TEXT_EXT or ext in OFFICE_EXT or ext in ("markdown", "makefile")


# Kinds that need the server to parse the whole payload.  PDF/image/audio/
# video are only handed to the browser via a URL, so a 25 MB standard PDF must
# still reach the browser's PDF reader instead of degrading to "大文件".
PARSE_KINDS = {"office", "archive", "code", "text", "markdown", "csv"}


def classify(ext: str, data: bytes) -> str:
    """Return the preview kind used by both the page and the inline fragment."""
    kind = _kind_of(ext)
    if kind:
        if kind in PARSE_KINDS and len(data) > MAX_PREVIEW_BYTES:
            return "too_large"
        return kind
    if len(data) > MAX_PREVIEW_BYTES:
        return "too_large"
    if ext in TEXT_EXT:
        return "code"
    if looks_binary(data):
        return "binary"
    return "code"


def body_fragment(kind: str, data: bytes, ext: str, filename: str = "") -> tuple[str | None, dict]:
    """Render a body fragment for renderable kinds; ``(None, meta)`` otherwise.

    ``kind`` is one of text/code/markdown/csv/office/archive; image/pdf/audio/
    video/binary/too_large are rendered by the caller because they need URLs.
    """
    if kind == "office":
        if not data:
            # 0 字节文件不是“加密/解析失败”，说清楚才不会让人以为文件坏了
            return ('<div class="notice">文件为空（0 字节），没有可预览的内容。</div>', {})
        rendered = office_preview.render(ext, data)
        if not rendered and data[:4] == b"PK\x03\x04":
            # 空 zip 容器（docx/xlsx 只含骨架、无 document 部件）也属于“文件为空壳”
            return ('<div class="notice">文档内容为空（只有容器骨架，没有正文），请下载后确认。</div>', {})
        if rendered:
            return '<div class="office">' + rendered + "</div>", {"office": ext}
        return ('<div class="notice">该文档解析失败（可能已加密或是旧版二进制格式），请下载后查看。</div>', {})
    if kind == "archive":
        return render_archive(data, ext)
    if kind in ("unsupported", "binary", "too_large"):
        return None, {}
    text, encoding = decode_text(data)
    text, truncated, reason = truncate_text(text)
    fragment, meta = render_text_fragment(text, ext, filename)
    meta["encoding"] = encoding
    if truncated:
        meta["truncated"] = True
        meta["truncated_reason"] = reason
        fragment += '<div class="notice">' + html.escape(reason) + "</div>"
    return fragment, meta


# ----------------------------------------------------------------- page shell --
PAGE_CSS = """
:root{color-scheme:light dark}
*{box-sizing:border-box}
body{margin:0;background:#f3f5f9;color:#1f2d3d;
  font:14px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
header{position:sticky;top:0;z-index:5;display:flex;gap:14px;align-items:center;flex-wrap:wrap;
  padding:10px 18px;background:#fff;border-bottom:1px solid #e3e9f1;box-shadow:0 1px 3px rgba(15,23,36,.04)}
header .file-ico{width:34px;height:34px;border-radius:9px;display:inline-flex;align-items:center;justify-content:center;
  background:#eaf2ff;color:#2f6fce;font-size:15px;font-weight:700;flex:none}
header .head-main{flex:1;min-width:220px;overflow:hidden}
header strong{display:block;font-size:15px;line-height:1.35;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
header .crumb{color:#57606a;font-size:12.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
header .meta{color:#8b949e;font-size:12px;margin-left:6px}
header .chips{display:flex;gap:6px;flex-wrap:wrap;margin-top:2px}
.chip{display:inline-flex;align-items:center;gap:4px;padding:1px 8px;border-radius:999px;
  background:#eef3fa;color:#3d5a80;font-size:12px}
.btn{display:inline-flex;align-items:center;gap:6px;padding:7px 13px;border-radius:8px;background:#2f81f7;color:#fff;
  text-decoration:none;font-size:13px;border:1px solid transparent;white-space:nowrap}
.btn:hover{filter:brightness(.96)}
.btn.ghost{background:#eef3fa;color:#2f6fce;border-color:#dbe3ec}
.btn.subtle{background:#fff;color:#3d5a80;border-color:#dbe3ec}
main{padding:16px 18px 40px;max-width:1280px;margin:0 auto}
.notice{background:#fff8e6;border:1px solid #f2dfa8;border-radius:9px;padding:11px 14px;margin:12px 0;color:#6b5200}
.muted{color:#8b949e}
a{color:#2f6fce}
/* code */
.code-view{border:1px solid #e3e9f1;border-radius:10px;background:#fff;overflow:hidden}
.code-toolbar{display:flex;align-items:center;gap:10px;padding:7px 12px;background:#f7f9fc;border-bottom:1px solid #e9eef5;
  font-size:12px;color:#57606a}
.lang-badge{padding:1px 8px;border-radius:999px;background:#e8f0fe;color:#2f6fce;font-weight:600}
.code-meta{color:#8b949e}
.wrap-btn{margin-left:auto;cursor:pointer;user-select:none;padding:2px 8px;border-radius:6px;border:1px solid #dbe3ec;background:#fff}
.code-wrap-cb:checked ~ .code-toolbar .wrap-btn{background:#2f81f7;border-color:#2f81f7;color:#fff}
.code-scroll{max-height:calc(100vh - 190px);overflow:auto}
.code{margin:0;padding:12px 0 14px;counter-reset:cl;font:12.5px/1.62 Consolas,"Cascadia Mono","Microsoft YaHei Mono",monospace;
  tab-size:4;white-space:pre}
.code .cl{display:block;counter-increment:cl;padding:0 14px 0 0;white-space:pre}
.code .cl::before{content:counter(cl);display:inline-block;width:3.4em;margin-right:14px;padding-right:8px;
  text-align:right;color:#a8b3c2;border-right:1px solid #eef2f7;user-select:none}
.code-wrap-cb:checked ~ .code-scroll .cl{white-space:pre-wrap;word-break:break-word;padding-right:14px}
.code-wrap-cb:checked ~ .code-scroll .cl::before{display:none}
.t-k{color:#cf222e}.t-t{color:#953800}.t-f{color:#8250df}.t-s{color:#0a3069}
.t-c{color:#6e7781;font-style:italic}.t-n{color:#0550ae}.t-v{color:#953800}
.t-a{color:#116329}.t-x{color:#116329}.t-e{color:#953800}.t-d{color:#8250df}
.t-p{color:#57606a}.t-b{color:#0550ae}
.plain-code{white-space:pre-wrap;word-break:break-word}
.diff-line{display:block;white-space:pre;padding:0 14px;font:12.5px/1.62 Consolas,"Cascadia Mono",monospace}
.diff-line.is-add{background:#e6ffec;color:#116329}
.diff-line.is-del{background:#ffebe9;color:#a40e26}
.diff-line.is-hunk{background:#f6f0ff;color:#8250df}
.diff-line.is-meta{color:#57606a;font-weight:600}
/* markdown */
.md-body{background:#fff;border:1px solid #e3e9f1;border-radius:10px;padding:20px 26px;max-width:none}
.md-body h2,.md-body h3,.md-body h4,.md-body h5{margin:20px 0 8px;line-height:1.35}
.md-body h2{font-size:20px;border-bottom:1px solid #eef2f7;padding-bottom:6px}
.md-body h3{font-size:17px}.md-body h4{font-size:15px}
.md-body p{margin:8px 0}
.md-body ul.md-list,.md-body ol.md-list{margin:8px 0;padding-left:24px}
.md-body li{margin:3px 0}
.md-body blockquote.md-quote{margin:10px 0;padding:6px 14px;border-left:3px solid #d0d7de;
  background:#f7f9fc;color:#57606a;border-radius:0 8px 8px 0}
.md-body pre.md-pre{margin:10px 0;padding:12px 14px;background:#f7f9fc;border:1px solid #e9eef5;border-radius:8px;
  overflow:auto;font:12.5px/1.6 Consolas,"Cascadia Mono",monospace;white-space:pre}
.md-body code.md-code{background:#f0f3f8;border-radius:5px;padding:1px 5px;
  font:12px Consolas,"Cascadia Mono",monospace}
.md-body hr.md-hr{border:0;border-top:1px solid #e3e9f1;margin:18px 0}
.md-body .md-task{vertical-align:-2px;margin-right:4px}
/* tables */
.doc-table{border-collapse:collapse;width:100%;background:#fff;border:1px solid #e3e9f1;border-radius:9px;overflow:hidden}
.doc-table th,.doc-table td{border:1px solid #e7ecf3;padding:6px 10px;font-size:13px;vertical-align:top;text-align:left}
.doc-table thead th,.doc-table th{background:#f6f8fb;color:#3d5a80;font-weight:600}
.doc-table .row-no{width:44px;text-align:right;color:#a8b3c2;background:#fafbfd;font-weight:400}
.csv-view{overflow:auto;max-height:calc(100vh - 200px)}
.csv-table{white-space:nowrap}
/* office shell */
.office{background:#fff;border:1px solid #e3e9f1;border-radius:10px;padding:22px 26px;max-width:100%;overflow:auto}
.office .doc-page{max-width:820px;margin:0 auto}
.office h1{font-size:24px;margin:10px 0 14px}.office h2{font-size:20px;margin:18px 0 10px}
.office h3{font-size:16px;margin:16px 0 8px}.office h4{font-size:14.5px;margin:14px 0 6px}
.office p{margin:7px 0}
.office .doc-gap{height:10px}
.office ul,.office ol{margin:7px 0;padding-left:24px}
.office li{margin:3px 0}
.office .doc-img{max-width:100%;height:auto;display:block;margin:10px auto;border:1px solid #eef2f7;border-radius:6px}
.office .doc-page-break{border:0;border-top:1px dashed #dbe3ec;margin:18px 0}
.office .doc-note{color:#8b949e;font-size:12px}
.office .doc-table{margin:10px 0}
.office .sheet-tabs{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 12px;padding:0;list-style:none}
.office .sheet-tabs a{padding:4px 10px;border-radius:999px;background:#eef3fa;text-decoration:none;font-size:12.5px}
.office .sheet{margin:0 0 26px}
.office .sheet h3{margin:6px 0 8px;font-size:15px}
.office .slide{border:1px solid #e7ecf3;border-radius:9px;padding:14px 18px;margin:0 0 16px;background:#fcfdff}
.office .slide h3{margin:0 0 8px;font-size:14px;color:#3d5a80}
/* media */
.image-wrap{text-align:center;background:#fff;border:1px solid #e3e9f1;border-radius:10px;padding:16px}
.image-wrap img{max-width:100%;height:auto;border-radius:4px}
.media-wrap{background:#fff;border:1px solid #e3e9f1;border-radius:10px;padding:18px;text-align:center}
.media-wrap audio,.media-wrap video{max-width:100%}
.binary-card{background:#fff;border:1px solid #e3e9f1;border-radius:10px;padding:26px;text-align:center}
.binary-card .big{font-size:40px;line-height:1;margin-bottom:10px;color:#8b949e}
@media (prefers-color-scheme:dark){
 body{background:#0d1117;color:#c9d1d9}
 header{background:#161b22;border-color:#30363d;box-shadow:none}
 header .file-ico{background:#1c2733;color:#79c0ff}
 header .crumb,header .meta{color:#8b949e}.chip{background:#1c2733;color:#9db8d6}
 .btn.ghost{background:#1c2733;color:#9db8d6;border-color:#30363d}.btn.subtle{background:#161b22;color:#9db8d6;border-color:#30363d}
 .code-view,.md-body,.office,.image-wrap,.media-wrap,.binary-card,.doc-table{background:#0d1117;border-color:#30363d}
 .code-toolbar{background:#161b22;border-color:#30363d;color:#8b949e}
 .lang-badge{background:#1c2733;color:#79c0ff}
 .wrap-btn{background:#161b22;border-color:#30363d;color:#9db8d6}
 .code .cl::before{color:#6e7781;border-color:#21262d}
 .t-k{color:#ff7b72}.t-t{color:#ffa657}.t-f{color:#d2a8ff}.t-s{color:#a5d6ff}
 .t-c{color:#8b949e}.t-n{color:#79c0ff}.t-v{color:#ffa657}.t-a,.t-x{color:#7ee787}
 .t-e{color:#ffa657}.t-d{color:#d2a8ff}.t-p{color:#8b949e}.t-b{color:#79c0ff}
 .md-body blockquote.md-quote{background:#161b22;border-color:#30363d;color:#8b949e}
 .md-body pre.md-pre{background:#161b22;border-color:#30363d}
 .md-body code.md-code{background:#1c2733}
 .doc-table th,.doc-table thead th{background:#161b22;color:#9db8d6}
 .doc-table .row-no{background:#11161d;color:#6e7781}
 .diff-line.is-add{background:#12261e;color:#7ee787}.diff-line.is-del{background:#3d1214;color:#ffa198}
 .diff-line.is-hunk{background:#272138;color:#d2a8ff}
 .notice{background:#2a2007;border-color:#5b4410;color:#e3c07a}
 .office .slide{background:#11161d;border-color:#30363d}
 .office .doc-img{border-color:#30363d}
}
"""


def _download_href(path: str, rev: str) -> str:
    from urllib.parse import quote

    href = "download?path=" + quote(path, safe="")
    if rev:
        href += "&rev=" + quote(rev, safe="")
    return href


def _raw_href(path: str, rev: str) -> str:
    from urllib.parse import quote

    href = "raw?path=" + quote(path, safe="")
    if rev:
        href += "&rev=" + quote(rev, safe="")
    return href


def pdf_href(path: str, rev: str = "") -> str:
    """直接打开浏览器 PDF 阅读器的地址（相对当前 preview 页）。

    NativeShell 下 Apache 给 /!/api 响应统一加了 X-Frame-Options: DENY（继承自
    <Location /!>），任何 iframe/object 内嵌 PDF 都会被浏览器拦成“拒绝连接”。
    因此 PDF 不内嵌：preview 端点 302 到 raw，浏览器用自己的阅读器全屏打开，
    工具栏/页面缩放/下载都在，和点“原始文件”效果一致。
    """
    return _raw_href(path, rev) + "#view=FitH"


def _back_href(name: str) -> str:
    from urllib.parse import quote

    return "/!/#/repos/" + quote(name, safe="") + "?tab=files"


def preview_page(
    name: str,
    path: str,
    data: bytes,
    revision: str,
    *,
    embed: bool = False,
) -> str:
    """Standalone preview page (new tab) for any supported repository file."""
    from urllib.parse import quote

    ext = file_ext(path)
    filename = os.path.basename(path)
    revision = str(revision or "").strip()
    rev_label = revision or "最新"
    rev_arg = "" if revision.lower() in ("", "最新", "head", "latest") else revision
    size_text = _human_size(len(data))
    kind = classify(ext, data)
    raw_href = _raw_href(path, rev_arg)
    download_href = _download_href(path, rev_arg)
    title = html.escape(filename)
    repo = html.escape(name)
    safe_path = html.escape(path)
    body = ""
    label = KIND_LABELS.get(kind) or ("文本" if ext in TEXT_EXT else "文件")
    if kind == "image":
        body = ('<div class="image-wrap"><img src="' + raw_href + '" alt="' + title + '"></div>')
    elif kind == "pdf":
        body = ('<div class="binary-card"><div class="big">PDF</div>'
                '<p>PDF 文档（' + size_text + '）由浏览器 PDF 阅读器打开，支持翻页、缩放与下载。</p>'
                '<div class="btn-row"><a class="btn" href="' + pdf_href(path, rev_arg) +
                '" target="_blank" rel="noopener">打开 PDF</a>'
                '<a class="btn subtle" href="' + download_href + '">下载文件</a></div></div>')
    elif kind == "audio":
        body = ('<div class="media-wrap"><audio controls preload="metadata" src="' + raw_href +
                '">当前浏览器不支持音频播放。</audio></div>')
    elif kind == "video":
        body = ('<div class="media-wrap"><video controls preload="metadata" src="' + raw_href +
                '">当前浏览器不支持视频播放。</video></div>')
    elif kind in ("office", "archive", "unsupported", "binary", "too_large"):
        fragment, _meta = body_fragment(kind, data, ext, filename)
        if fragment:
            body = fragment
        else:
            hint = "该文件类型暂不支持网页预览" if kind == "unsupported" else "该文件是二进制文件，无法在线预览"
            body = ('<div class="binary-card"><div class="big">📦</div><p>' + hint +
                    '。</p><p class="muted">' + size_text + "</p></div>")
    else:
        if looks_binary(data) and ext not in TEXT_EXT:
            body = ('<div class="binary-card"><div class="big">📦</div><p>该文件是二进制文件，无法在线预览。</p>' +
                    '<p class="muted">' + size_text + "</p></div>")
            label = KIND_LABELS["binary"]
        else:
            fragment, meta = body_fragment("code", data, ext, filename)
            body = fragment or '<div class="notice">无法解析该文件，请下载后查看。</div>'
            if meta.get("language"):
                label = meta["language"]

    chips = ('<span class="chip">' + html.escape(label) + "</span>" +
             '<span class="chip">' + size_text + "</span>")
    if rev_label == "最新":
        chips += '<span class="chip">最新版本</span>'
    else:
        chips += '<span class="chip">r' + html.escape(rev_label) + "</span>"
    if embed:
        return '<div class="preview-embed">' + body + "</div>"
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<meta name=\"color-scheme\" content=\"light dark\">"
        "<link rel=\"icon\" href=\"data:,\">"
        "<title>" + title + " · " + repo + "</title>"
        "<style>" + PAGE_CSS + "</style></head><body>"
        "<header>"
        '<span class="file-ico">' + html.escape((ext or "?")[:3].upper()) + "</span>"
        '<div class="head-main"><strong>' + title + "</strong>"
        '<div class="crumb">' + repo + " · " + safe_path + "</div>"
        '<div class="chips">' + chips + "</div></div>"
        '<a class="btn" href="' + download_href + '">下载文件</a>'
        '<a class="btn ghost" href="' + raw_href + '" target="_blank" rel="noopener">原始文件</a>'
        '<a class="btn subtle" href="' + _back_href(name) + '">返回仓库文件</a>'
        "</header>"
        "<main>" + body + "</main></body></html>"
    )
