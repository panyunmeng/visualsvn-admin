"""Pure-stdlib renderer for common Office files (no external dependencies).

The console ships on Windows without LibreOffice/python-docx/openpyxl, so
DOCX/XLSX/PPTX/ODF are parsed straight from their ZIP+XML containers with
``zipfile`` + ``ElementTree`` and converted into a safe HTML fragment.

Public contract kept from the previous, text-only version::

    render(kind: str, data: bytes) -> str | None

``kind`` is one of ``docx``/``xlsx``/``pptx``/``odt``/``ods``/``odp``.  The
returned fragment is injected into a page by the caller (which wraps it in
``<div class="office">``); it never contains ``<script>``/``<style>`` tags and
all document text is HTML-escaped, so a hostile repository file cannot inject
markup.  Hyperlinks are limited to http/https/mailto, image bytes are emitted
as ``data:`` URIs, and image size/count as well as row/sheet/slide counts are
capped so a huge document cannot blow up the preview page.

Legacy binary formats (.doc/.xls/.ppt) are not parsable this way and are
handled by the caller (they fall back to a download hint).
"""
from __future__ import annotations

import base64
import html
import io
import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import date, timedelta

# --------------------------------------------------------------------- limits --
MAX_MEDIA_BYTES = 4 * 1024 * 1024        # single embedded image
MAX_MEDIA_TOTAL_BYTES = 8 * 1024 * 1024  # all embedded images together
MAX_MEDIA_COUNT = 60
MAX_SHEETS = 12
MAX_SHEET_ROWS = 300
MAX_SHEET_COLS = 40
MAX_SLIDES = 60
MAX_SLIDE_PARAS = 200
MAX_BLOCKS = 6000                        # ODF safety net
MAX_HTML_CHARS = 4_000_000
EMU_PER_PX = 9525.0

_IMAGE_MIME = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "bmp": "image/bmp",
    "webp": "image/webp",
}
# Formats a browser cannot show inline; render a short note instead.
_IMAGE_SKIP = {"svg", "emf", "wmf", "tif", "tiff", "ico", "eps", "pict"}

REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XLINK_NS = "http://www.w3.org/1999/xlink"
_HEX_RE = re.compile(r"^[0-9A-Fa-f]{6}$")

_SAFE_URL_RE = re.compile(r"^(?:https?://|mailto:)", re.I)
_PART_REF_RE = re.compile(r"^([A-Za-z]+)(\d+):([A-Za-z]+)(\d+)$")

# Word highlight names -> CSS colours.
_HIGHLIGHT = {
    "yellow": "#ffff00", "green": "#00ff00", "cyan": "#00ffff",
    "magenta": "#ff00ff", "blue": "#0000ff", "red": "#ff0000",
    "darkblue": "#000080", "darkcyan": "#008080", "darkgreen": "#008000",
    "darkmagenta": "#800080", "darkred": "#800000", "darkyellow": "#808000",
    "darkgray": "#808080", "lightgray": "#c0c0c0", "black": "#000000",
    "white": "#ffffff",
}

# Word numbering formats that mean "ordered list".
_ORDERED_FMTS = {
    "decimal", "decimalzero", "lowerletter", "upperletter", "lowerroman",
    "upperroman", "ordinal", "cardinaltext", "ordinaltext", "hex", "chicago",
    "ideographdigital", "japanesecounting", "taiwanesecounting",
    "decimalenclosedcircle", "decimalenclosedfullstop",
    "decimalenclosedparen", "decimalfullwidth", "decimalfullwidth2", "aiueo",
    "iroha", "decimalhalfwidth", "japaneselegal", "taiwanesedigital",
    "chinesecounting", "chinesecountingthousand", "chineselegalsimplified",
    "koreancounting", "koreanlegal", "russianlower", "russianupper",
    "hebrew1", "hebrew2", "arabicalpha", "arabicabjad", "hindivowels",
    "hindiconsonants", "hindinumbers", "thainumbers", "vietnamesecounting",
    "numberindash", "decimalfullwidth", "taiwanesecountingthousand",
}

# Builtin Excel number formats used without an explicit formatCode.
_BUILTIN_FORMATS = {
    "1": ("number", 0, False),
    "2": ("number", 2, False),
    "3": ("number", 0, True),
    "4": ("number", 2, True),
    "9": ("percent", 0, False),
    "10": ("percent", 2, False),
    "11": ("number", 2, False),
    "37": ("number", 0, True),
    "38": ("number", 0, True),
    "39": ("number", 2, True),
    "40": ("number", 2, True),
    "48": ("number", 0, False),
    "49": ("text", None, False),
}


# -------------------------------------------------------------------- helpers --
def _local(tag: str) -> str:
    """Local name of an ElementTree tag (drops the ``{namespace}`` prefix)."""
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _esc(text) -> str:
    return html.escape("" if text is None else str(text), quote=True)


def _attr(node, name: str):
    """First attribute whose *local* name matches ``name`` (namespace agnostic)."""
    if node is None:
        return None
    for key, value in node.attrib.items():
        if _local(key) == name:
            return value
    return None


def _attr_ns(node, namespace: str, name: str):
    if node is None:
        return None
    return node.get("{%s}%s" % (namespace, name))


def _children(node, name: str):
    if node is None:
        return []
    return [child for child in node if _local(child.tag) == name]


def _first(node, name: str):
    if node is None:
        return None
    for child in node:
        if _local(child.tag) == name:
            return child
    return None


def _iter_desc(node, name: str):
    if node is None:
        return []
    return [child for child in node.iter() if _local(child.tag) == name]


def _xml(zf: zipfile.ZipFile, name: str):
    return ET.fromstring(zf.read(name))


def _safe_url(value: str) -> str:
    """Only http(s)/mailto links survive; anything else is dropped."""
    target = (value or "").strip()
    if not target or not _SAFE_URL_RE.match(target):
        return ""
    if any(ch in target for ch in "\r\n\t"):
        return ""
    return target


def _hex_color(value: str) -> str:
    value = (value or "").strip()
    return "#" + value.lower() if _HEX_RE.match(value) else ""


def _toggle(node) -> bool:
    """OOXML on/off property: missing val means on, 0/false/none means off."""
    if node is None:
        return False
    val = _attr(node, "val")
    if val is None:
        return True
    return val.strip().lower() not in ("0", "false", "off", "none")


def _style_attr(color: str = "", background: str = "", size: int = 0) -> str:
    parts = []
    if color:
        parts.append("color:" + color)
    if background:
        parts.append("background:" + background)
    if size:
        parts.append("font-size:%dpx" % size)
    return ";".join(parts)


def _apply_run_fmt(inner: str, fmt: dict) -> str:
    """Wrap already-escaped run text with the inline formatting it carries."""
    if not inner:
        return inner
    vert = fmt.get("vert")
    if vert == "superscript":
        inner = "<sup>" + inner + "</sup>"
    elif vert == "subscript":
        inner = "<sub>" + inner + "</sub>"
    if fmt.get("strike"):
        inner = "<s>" + inner + "</s>"
    if fmt.get("underline"):
        inner = "<u>" + inner + "</u>"
    if fmt.get("italic"):
        inner = "<em>" + inner + "</em>"
    if fmt.get("bold"):
        inner = "<strong>" + inner + "</strong>"
    style = _style_attr(fmt.get("color", ""), fmt.get("highlight", ""), fmt.get("size", 0))
    if style:
        inner = '<span style="' + _esc(style) + '">' + inner + "</span>"
    return inner


def _emu_to_px(value) -> int:
    try:
        px = int(round(int(value) / EMU_PER_PX))
    except (TypeError, ValueError):
        return 0
    return px if 0 < px < 20000 else 0


def _resolve_part(base_part: str, target: str) -> str:
    """Resolve an OOXML relationship target into a ZIP member name."""
    target = (target or "").replace("\\", "/").strip()
    if not target:
        return ""
    if target.startswith("/"):
        return posixpath.normpath(target.lstrip("/"))
    return posixpath.normpath(posixpath.join(posixpath.dirname(base_part), target))


def _rels(zf: zipfile.ZipFile, part: str) -> dict:
    """``{rId: (TargetMode, Target)}`` for one package part (empty on failure)."""
    base, _, filename = part.rpartition("/")
    rels_name = (base + "/_rels/" + filename + ".rels") if base else ("_rels/" + filename + ".rels")
    try:
        root = _xml(zf, rels_name)
    except Exception:
        return {}
    out = {}
    for rel in root:
        if _local(rel.tag) != "Relationship":
            continue
        rid = rel.get("Id")
        target = rel.get("Target") or ""
        if rid and target:
            out[rid] = (rel.get("TargetMode") or "", target)
    return out


class _Media:
    """Read embedded images once, cap their size/count, emit data URIs."""

    def __init__(self, zf: zipfile.ZipFile):
        self._zf = zf
        self._cache: dict[str, tuple[str, str]] = {}
        self._count = 0
        self._total = 0

    def uri(self, part: str) -> tuple[str, str]:
        """Return ``(data_uri, note)``; exactly one of them is non-empty."""
        part = (part or "").strip()
        if not part:
            return "", "图片引用缺失"
        cached = self._cache.get(part)
        if cached is not None:
            return cached
        base = part.rsplit("/", 1)[-1]
        ext = base.rsplit(".", 1)[-1].lower() if "." in base else ""
        if ext in _IMAGE_SKIP:
            result = ("", "暂不支持预览的图片格式：" + ext.upper())
        elif ext not in _IMAGE_MIME:
            result = ("", "暂不支持预览的图片格式：" + (ext.upper() or "未知"))
        elif self._count >= MAX_MEDIA_COUNT:
            result = ("", "图片数量超出预览上限")
        else:
            raw = b""
            try:
                info = self._zf.getinfo(part)
                if info.file_size > MAX_MEDIA_BYTES:
                    result = ("", "图片过大，已跳过")
                    self._cache[part] = result
                    return result
                raw = self._zf.read(part)
            except Exception:
                raw = b""
            if not raw:
                result = ("", "图片读取失败")
            elif len(raw) > MAX_MEDIA_BYTES:
                result = ("", "图片过大，已跳过")
            elif self._total + len(raw) > MAX_MEDIA_TOTAL_BYTES:
                result = ("", "图片总量超出预览上限")
            else:
                self._count += 1
                self._total += len(raw)
                encoded = base64.b64encode(raw).decode("ascii")
                result = ("data:" + _IMAGE_MIME[ext] + ";base64," + encoded, "")
        self._cache[part] = result
        return result


def _image_html(media: _Media, part: str, width: int = 0, height: int = 0,
                alt: str = "图片") -> str:
    uri, note = media.uri(part)
    if not uri:
        return '<span class="doc-note">[' + _esc(note or "图片无法显示") + "]</span>"
    attrs = ['class="doc-img"', 'src="' + uri + '"', 'alt="' + _esc(alt) + '"']
    if width:
        attrs.append('width="%d"' % width)
    if height:
        attrs.append('height="%d"' % height)
    return "<img " + " ".join(attrs) + ">"


# ============================================================== DOCX (Word) ==
_HEADING_KEY_RE = re.compile(r"^(?:heading|标题)([1-9])$")


def _docx_styles(zf: zipfile.ZipFile) -> dict:
    """styleId -> {name, based, outline}; tolerant of missing styles.xml."""
    styles: dict[str, dict] = {}
    try:
        root = _xml(zf, "word/styles.xml")
    except Exception:
        return styles
    for style in _iter_desc(root, "style"):
        sid = _attr(style, "styleId")
        if not sid:
            continue
        name_el = _first(style, "name")
        based_el = _first(style, "basedOn")
        ppr = _first(style, "pPr")
        outline_el = _first(ppr, "outlineLvl")
        outline = None
        if outline_el is not None:
            try:
                outline = int(_attr(outline_el, "val") or 0)
            except (TypeError, ValueError):
                outline = None
        styles[sid] = {
            "name": _attr(name_el, "val") or sid,
            "based": _attr(based_el, "val") or "",
            "outline": outline,
        }
    return styles


def _style_outline(styles: dict, style_id: str, seen=None):
    """Walk basedOn until an outlineLvl is found (cycle-safe)."""
    seen = seen or set()
    if not style_id or style_id in seen:
        return None
    seen.add(style_id)
    info = styles.get(style_id) or {}
    if info.get("outline") is not None:
        return info["outline"]
    return _style_outline(styles, info.get("based") or "", seen)


def _docx_heading_level(style_id: str, styles: dict) -> int:
    """0 = body text; 1..4 = heading level mapped onto h1..h4."""
    if not style_id:
        return 0
    info = styles.get(style_id) or {}
    candidates = [info.get("name") or "", style_id]
    for candidate in candidates:
        key = re.sub(r"\s+", "", str(candidate)).lower()
        match = _HEADING_KEY_RE.match(key)
        if match:
            return min(4, int(match.group(1)))
        if key in ("title", "标题"):
            return 1
        if key in ("subtitle", "副标题"):
            return 2
    outline = _style_outline(styles, style_id)
    if outline is not None and 0 <= outline <= 8:
        return min(4, outline + 1)
    return 0


def _docx_numbering(zf: zipfile.ZipFile) -> dict:
    """numId -> {ilvl: numFmt}."""
    out: dict[str, dict] = {}
    try:
        root = _xml(zf, "word/numbering.xml")
    except Exception:
        return out
    abstracts: dict[str, dict] = {}
    for abstract in _iter_desc(root, "abstractNum"):
        aid = _attr(abstract, "abstractNumId")
        if aid is None:
            continue
        levels = {}
        for lvl in _children(abstract, "lvl"):
            try:
                ilvl = int(_attr(lvl, "ilvl") or 0)
            except (TypeError, ValueError):
                ilvl = 0
            fmt = _attr(_first(lvl, "numFmt"), "val") or "bullet"
            levels[ilvl] = fmt
        abstracts[aid] = levels
    for num in _iter_desc(root, "num"):
        nid = _attr(num, "numId")
        if nid is None:
            continue
        aid = _attr(_first(num, "abstractNumId"), "val") or ""
        out[nid] = dict(abstracts.get(aid, {}))
    return out


class _DocxCtx:
    __slots__ = ("part", "styles", "numbering", "rels", "media")

    def __init__(self, zf: zipfile.ZipFile):
        self.part = "word/document.xml"
        self.styles = _docx_styles(zf)
        self.numbering = _docx_numbering(zf)
        self.rels = _rels(zf, self.part)
        self.media = _Media(zf)


def _docx_run_fmt(run) -> dict:
    fmt: dict = {}
    rpr = _first(run, "rPr")
    if rpr is None:
        return fmt
    if _toggle(_first(rpr, "b")) or _toggle(_first(rpr, "bCs")):
        fmt["bold"] = True
    if _toggle(_first(rpr, "i")) or _toggle(_first(rpr, "iCs")):
        fmt["italic"] = True
    underline = _first(rpr, "u")
    if underline is not None:
        val = (_attr(underline, "val") or "").strip().lower()
        if val not in ("", "none"):
            fmt["underline"] = True
    strike = _first(rpr, "strike")
    if strike is None:
        strike = _first(rpr, "dstrike")
    if _toggle(strike):
        fmt["strike"] = True
    color = _first(rpr, "color")
    if color is not None:
        value = _hex_color(_attr(color, "val") or "")
        if value:
            fmt["color"] = value
    highlight = _first(rpr, "highlight")
    if highlight is not None:
        name = (_attr(highlight, "val") or "").strip().lower()
        if name in _HIGHLIGHT:
            fmt["highlight"] = _HIGHLIGHT[name]
    vert = _first(rpr, "vertAlign")
    if vert is not None:
        value = (_attr(vert, "val") or "").strip().lower()
        if value in ("superscript", "subscript"):
            fmt["vert"] = value
    size = _first(rpr, "sz")
    if size is not None:
        try:
            half_points = int(_attr(size, "val") or 0)
        except (TypeError, ValueError):
            half_points = 0
        px = int(round(half_points * 2.0 / 3.0))
        if 6 <= px <= 200:
            fmt["size"] = px
    return fmt


def _docx_graphic(element, ctx: _DocxCtx) -> str:
    """Render a w:drawing / w:pict inline image (data URI, or a note)."""
    blip = None
    imagedata = None
    extent = None
    for node in element.iter():
        tag = _local(node.tag)
        if tag == "blip" and blip is None:
            blip = node
        elif tag == "imagedata" and imagedata is None:
            imagedata = node
        elif tag == "extent" and extent is None:
            extent = node
    rid = None
    if blip is not None:
        rid = _attr(blip, "embed") or _attr(blip, "link")
    elif imagedata is not None:
        rid = _attr(imagedata, "id") or _attr(imagedata, "relid")
    if not rid:
        return '<span class="doc-note">[图片无法显示]</span>'
    _mode, target = ctx.rels.get(rid, ("", ""))
    if not target:
        return '<span class="doc-note">[图片引用缺失]</span>'
    width = height = 0
    if extent is not None:
        width = _emu_to_px(_attr(extent, "cx"))
        height = _emu_to_px(_attr(extent, "cy"))
    return _image_html(ctx.media, _resolve_part(ctx.part, target), width, height)


def _docx_run(run, ctx: _DocxCtx) -> list:
    """Inline atoms of a run: ``("html", str)`` or ``("page", None)``."""
    fmt = _docx_run_fmt(run)
    atoms: list = []
    for child in run:
        tag = _local(child.tag)
        if tag == "rPr":
            continue
        if tag == "t":
            text = child.text or ""
            if text:
                atoms.append(("html", _apply_run_fmt(_esc(text), fmt)))
        elif tag == "tab":
            atoms.append(("html", _apply_run_fmt("\t", fmt)))
        elif tag == "br":
            if (_attr(child, "type") or "").strip().lower() == "page":
                atoms.append(("page", None))
            else:
                atoms.append(("html", "<br>"))
        elif tag == "cr":
            atoms.append(("html", "<br>"))
        elif tag == "noBreakHyphen":
            atoms.append(("html", _apply_run_fmt("-", fmt)))
        elif tag in ("drawing", "pict"):
            graphic = _docx_graphic(child, ctx)
            if graphic:
                atoms.append(("html", graphic))
        # w:object / w:sym / field instructions are not rendered as text.
    return atoms


def _docx_inline(parent, ctx: _DocxCtx) -> list:
    """Flatten one paragraph level into inline atoms, following document order."""
    chunks: list = []
    for child in parent:
        tag = _local(child.tag)
        if tag == "r":
            chunks.extend(_docx_run(child, ctx))
        elif tag == "hyperlink":
            rid = _attr_ns(child, REL_NS, "id")
            _mode, target = ctx.rels.get(rid, ("", "")) if rid else ("", "")
            href = _safe_url(target)
            inner = _docx_inline(child, ctx)
            if href:
                chunks.extend(
                    ("html", '<a href="' + _esc(href) + '" target="_blank" rel="noopener noreferrer">' + payload + "</a>")
                    if kind == "html" else (kind, payload)
                    for kind, payload in inner
                )
            else:
                chunks.extend(inner)
        elif tag in (
            "ins", "del", "moveTo", "moveFrom", "smartTag", "sdt", "sdtContent",
            "customXml", "fldSimple", "dir", "bdo", "sdtPr",
        ):
            chunks.extend(_docx_inline(child, ctx))
        elif tag == "oMath":
            text = "".join(node.text or "" for node in child.iter() if _local(node.tag) == "t")
            if text:
                chunks.append(("html", _esc(text)))
        elif tag in ("pPr", "rPr"):
            continue
        elif tag in (
            "bookmarkStart", "bookmarkEnd", "proofErr", "permStart", "permEnd",
            "commentRangeStart", "commentRangeEnd", "commentReference",
            "lastRenderedPageBreak", "sectPr",
        ):
            continue
        else:
            # Unknown inline container: descend for any runs inside it.
            chunks.extend(_docx_inline(child, ctx))
    return chunks


def _docx_paragraph(p, ctx: _DocxCtx, allow_heading: bool = True):
    """Render one paragraph. Returns None for blank paragraphs.

    The result is ``{"pages": [html per page segment], "level": 0..4,
    "list": None|{num_id, level, fmt}, "sect": bool}``; page breaks split the
    paragraph into segments so the caller can emit ``<hr class="doc-page-break">``
    between block-level elements instead of nesting an ``hr`` inside ``<p>``.
    """
    ppr = _first(p, "pPr")
    style_id = (_attr(_first(ppr, "pStyle"), "val") or "") if ppr is not None else ""
    level = 0
    if allow_heading:
        level = _docx_heading_level(style_id, ctx.styles)
        if ppr is not None:
            outline_el = _first(ppr, "outlineLvl")
            if outline_el is not None:
                try:
                    lv = int(_attr(outline_el, "val") or 0)
                except (TypeError, ValueError):
                    lv = 0
                level = min(4, max(1, lv + 1))
    list_info = None
    if ppr is not None:
        num_pr = _first(ppr, "numPr")
        if num_pr is not None:
            num_id = _attr(_first(num_pr, "numId"), "val") or "0"
            try:
                ilvl = int(_attr(_first(num_pr, "ilvl"), "val") or 0)
            except (TypeError, ValueError):
                ilvl = 0
            if num_id != "0":
                fmt = ctx.numbering.get(num_id, {}).get(ilvl, "bullet")
                list_info = {"num_id": num_id, "level": max(0, min(ilvl, 8)), "fmt": fmt}
    chunks = _docx_inline(p, ctx)
    pages: list[list[str]] = [[]]
    for kind, payload in chunks:
        if kind == "page":
            pages.append([])
        elif payload:
            pages[-1].append(payload)
    has_text = any(part for part in pages)
    has_page = len(pages) > 1
    if not has_text and not has_page:
        return None
    sect = ppr is not None and _first(ppr, "sectPr") is not None
    return {
        "pages": ["".join(part) for part in pages],
        "level": level,
        "list": list_info,
        "sect": sect,
    }


def _docx_cell_bold(tc) -> bool:
    """True when every text-bearing run in the cell is bold (header heuristic)."""
    found = False
    for run in _iter_desc(tc, "r"):
        text = "".join(
            node.text or "" for node in run.iter() if _local(node.tag) in ("t", "delText")
        )
        if not text.strip():
            continue
        found = True
        if not _docx_run_fmt(run).get("bold"):
            return False
    return found


def _docx_cell_content(tc, ctx: _DocxCtx) -> str:
    parts: list[str] = []

    def walk(node) -> None:
        for child in node:
            tag = _local(child.tag)
            if tag == "p":
                para = _docx_paragraph(child, ctx, allow_heading=False)
                if para:
                    # Cell text stays inline; separate paragraphs with <br>.
                    parts.append("".join(para["pages"]))
            elif tag == "tbl":
                continue  # nested tables are not rendered inside a cell
            elif tag in ("sdt", "sdtContent", "ins", "del", "customXml"):
                walk(child)

    walk(tc)
    return "<br>".join(part for part in parts if part)


def _docx_table(tbl, ctx: _DocxCtx) -> str:
    rows = []
    for tr in _children(tbl, "tr"):
        tr_pr = _first(tr, "trPr")
        header_flag = any(_local(node.tag) == "tblHeader" for node in (tr_pr or []))
        cells = []
        for tc in _children(tr, "tc"):
            tc_pr = _first(tc, "tcPr")
            colspan = 1
            vmerge = ""
            shade = ""
            if tc_pr is not None:
                grid_span = _first(tc_pr, "gridSpan")
                if grid_span is not None:
                    try:
                        colspan = max(1, int(_attr(grid_span, "val") or 1))
                    except (TypeError, ValueError):
                        colspan = 1
                vmerge_el = _first(tc_pr, "vMerge")
                if vmerge_el is not None:
                    value = (_attr(vmerge_el, "val") or "continue").strip().lower()
                    vmerge = "restart" if value == "restart" else "continue"
                shd = _first(tc_pr, "shd")
                if shd is not None:
                    shade = _hex_color(_attr(shd, "fill") or "")
            cells.append({
                "html": _docx_cell_content(tc, ctx),
                "colspan": min(colspan, MAX_SHEET_COLS),
                "vmerge": vmerge,
                "shade": shade,
                "bold": _docx_cell_bold(tc),
            })
        if cells:
            rows.append({"cells": cells, "header": header_flag})

    if not rows:
        return ""

    # Resolve vertical merges row by row: a continuation cell extends the
    # restart cell found in the previous row at the same column.
    for row in rows:
        col = 0
        for cell in row["cells"]:
            cell["col"] = col
            col += cell["colspan"]
    active: dict[int, dict] = {}
    for row in rows:
        new_active: dict[int, dict] = {}
        for cell in row["cells"]:
            col = cell["col"]
            if cell["vmerge"] == "restart":
                cell["rowspan"] = 1
                new_active[col] = cell
            elif cell["vmerge"] == "continue":
                anchor = active.get(col)
                if anchor is not None:
                    anchor["rowspan"] = anchor.get("rowspan", 1) + 1
                    cell["skip"] = True
                    new_active[col] = anchor
                else:
                    # Orphan continuation: degrade to a normal (empty) cell.
                    cell["vmerge"] = ""
        active = new_active

    first = rows[0]
    header_row = first["header"]
    if not header_row:
        candidates = [cell for cell in first["cells"] if cell["html"].strip()]
        header_row = bool(candidates) and all(cell["bold"] for cell in candidates)

    def cell_html(cell: dict, tag: str) -> str:
        attrs = ""
        if cell.get("colspan", 1) > 1:
            attrs += ' colspan="%d"' % cell["colspan"]
        if cell.get("rowspan", 1) > 1:
            attrs += ' rowspan="%d"' % cell["rowspan"]
        if cell.get("shade"):
            attrs += ' style="background:%s"' % cell["shade"]
        return "<" + tag + attrs + ">" + cell["html"] + "</" + tag + ">"

    out = ['<table class="doc-table">']
    head_row_index = 0 if header_row else -1
    if header_row:
        out.append("<thead><tr>" + "".join(
            cell_html(cell, "th") for cell in first["cells"] if not cell.get("skip")
        ) + "</tr></thead>")
    out.append("<tbody>")
    for index, row in enumerate(rows):
        if index == head_row_index:
            continue
        out.append("<tr>" + "".join(
            cell_html(cell, "td") for cell in row["cells"] if not cell.get("skip")
        ) + "</tr>")
    out.append("</tbody></table>")
    return "".join(out)


class _ListBuilder:
    """Nested ``<ul>/<ol>`` builder driven by (numId, ilvl, numFmt)."""

    def __init__(self, sink: list):
        self.sink = sink
        self.stack: list[dict] = []

    def _open(self, tag: str, num_id: str) -> None:
        self.sink.append("<" + tag + ">")
        self.stack.append({"tag": tag, "numId": num_id, "li_open": False})

    def _close_top(self) -> None:
        top = self.stack.pop()
        if top["li_open"]:
            self.sink.append("</li>")
        self.sink.append("</" + top["tag"] + ">")
        if self.stack:
            # The parent <li> stays open to contain the nested list.
            self.stack[-1]["li_open"] = True

    def item(self, level: int, fmt: str, num_id: str, content: str) -> None:
        tag = "ol" if (fmt or "").strip().lower() in _ORDERED_FMTS else "ul"
        level = max(0, min(level, 8))
        while len(self.stack) > level + 1:
            self._close_top()
        if not self.stack:
            self._open(tag, num_id)
        else:
            top = self.stack[-1]
            if len(self.stack) - 1 == level:
                if top["tag"] != tag or top["numId"] != num_id:
                    self._close_top()
                    self._open(tag, num_id)
                elif top["li_open"]:
                    self.sink.append("</li>")
                    top["li_open"] = False
            else:
                while len(self.stack) < level + 1:
                    self._open(tag, num_id)
        self.sink.append("<li>" + content)
        self.stack[-1]["li_open"] = True

    def close(self) -> None:
        while self.stack:
            self._close_top()


def _docx_blocks(container, ctx: _DocxCtx) -> str:
    out: list[str] = []
    lists = _ListBuilder(out)
    pending_gap = False

    def flush_gap() -> None:
        nonlocal pending_gap
        if pending_gap:
            out.append('<div class="doc-gap"></div>')
            pending_gap = False

    def walk(node) -> None:
        nonlocal pending_gap
        for child in node:
            tag = _local(child.tag)
            if tag == "p":
                para = _docx_paragraph(child, ctx)
                if para is None:
                    if not lists.stack:
                        pending_gap = True
                    continue
                flush_gap()
                if para["list"]:
                    lists.item(
                        para["list"]["level"],
                        para["list"]["fmt"],
                        para["list"]["num_id"],
                        "".join(para["pages"]),
                    )
                else:
                    lists.close()
                    opening = "h%d" % para["level"] if para["level"] else "p"
                    for index, page in enumerate(para["pages"]):
                        if index:
                            out.append('<hr class="doc-page-break">')
                        if page:
                            out.append("<" + opening + ">" + page + "</" + opening + ">")
                if para["sect"]:
                    lists.close()
                    out.append('<hr class="doc-page-break">')
            elif tag == "tbl":
                flush_gap()
                lists.close()
                table = _docx_table(child, ctx)
                if table:
                    out.append(table)
            elif tag == "sdt":
                content = _first(child, "sdtContent")
                if content is not None:
                    walk(content)
            elif tag in ("ins", "del", "moveTo", "moveFrom", "customXml", "sdtContent"):
                walk(child)
            elif tag == "sectPr":
                continue
            else:
                # Unknown block container: only descend if it may hold blocks.
                if any(_local(node.tag) in ("p", "tbl") for node in child.iter()):
                    walk(child)

    walk(container)
    lists.close()
    return "".join(out)


def docx_html(data: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(bytes(data))) as zf:
            root = _xml(zf, "word/document.xml")
            body = _first(root, "body")
            if body is None:
                return None
            ctx = _DocxCtx(zf)
            content = _docx_blocks(body, ctx)
            if not content:
                return None
            return '<div class="doc-page">' + content + "</div>"
    except Exception:
        return None


# ============================================================ XLSX (Excel) ==
def _shared_strings(zf: zipfile.ZipFile) -> list[str]:
    try:
        root = _xml(zf, "xl/sharedStrings.xml")
    except Exception:
        return []
    values = []
    for si in _children(root, "si"):
        values.append("".join(node.text or "" for node in si.iter() if _local(node.tag) == "t"))
    return values


def _sheet_targets(zf: zipfile.ZipFile) -> list[tuple[str, str]]:
    workbook = None
    rels = {}
    try:
        workbook = _xml(zf, "xl/workbook.xml")
        rels = _rels(zf, "xl/workbook.xml")
    except Exception:
        workbook = None
    names = set(zf.namelist())
    out: list[tuple[str, str]] = []
    if workbook is not None:
        sheets = _first(workbook, "sheets")
        for sheet in _children(sheets, "sheet"):
            name = sheet.get("name") or "Sheet"
            rid = _attr_ns(sheet, REL_NS, "id")
            target = rels.get(rid, ("", ""))[1] if rid else ""
            part = _resolve_part("xl/workbook.xml", target) if target else ""
            if part and part in names:
                out.append((name, part))
    if out:
        return out
    # Fallback: no usable workbook/rels - list worksheet parts in order.
    found = [name for name in names if re.match(r"^xl/worksheets/sheet\d+\.xml$", name)]
    found.sort(key=lambda value: int(re.search(r"(\d+)", value.rsplit("/", 1)[-1]).group(1)))
    for part in found:
        label = part.rsplit("/", 1)[-1].replace(".xml", "")
        out.append((label, part))
    return out


def _xlsx_styles(zf: zipfile.ZipFile) -> tuple[dict, list]:
    """Return (custom numFmtId -> formatCode, cellXfs numFmtId list)."""
    custom: dict[str, str] = {}
    xfs: list[str] = []
    try:
        root = _xml(zf, "xl/styles.xml")
    except Exception:
        return custom, xfs
    for num_fmt in _iter_desc(root, "numFmt"):
        fid = _attr(num_fmt, "numFmtId")
        code = _attr(num_fmt, "formatCode")
        if fid is not None and code is not None:
            custom[str(fid)] = code
    cell_xfs = _first(root, "cellXfs")
    for xf in _children(cell_xfs, "xf"):
        xfs.append(str(_attr(xf, "numFmtId") or "0"))
    return custom, xfs


def _numfmt_decimals(code: str) -> int:
    match = re.search(r"\.([0#]+)", code or "")
    if not match:
        return 0
    return sum(1 for ch in match.group(1) if ch == "0")


def _classify_numfmt(code: str) -> tuple[str, int | None, bool]:
    cleaned = re.sub(r'"[^"]*"', "", code or "")
    cleaned = re.sub(r"\\\\.", "", cleaned)
    cleaned = re.sub(r"\[[^\]]*\]", "", cleaned)
    low = cleaned.lower()
    if not low.strip():
        return "general", None, False
    if "%" in cleaned:
        decimals = _numfmt_decimals(cleaned.split("%", 1)[0])
        return "percent", decimals, False
    has_date = bool(re.search(r"[yd]", low)) or "mmm" in low
    has_time = bool(re.search(r"[hs]", low)) or "am/pm" in low
    if not has_date and not has_time:
        has_date = bool(re.search(r"(?<![a-z])m(?![a-z])", low))
    if has_date and has_time:
        return "datetime", 0, False
    if has_date:
        return "date", 0, False
    if has_time:
        return "time", 0, False
    return "number", _numfmt_decimals(cleaned), "," in cleaned


def _cell_format(style_index, custom: dict, xfs: list) -> tuple[str, int | None, bool]:
    try:
        idx = int(style_index or 0)
    except (TypeError, ValueError):
        idx = 0
    if idx < 0 or idx >= len(xfs):
        return "general", None, False
    fmt_id = xfs[idx]
    if fmt_id in custom:
        return _classify_numfmt(custom[fmt_id])
    if fmt_id in _BUILTIN_FORMATS:
        return _BUILTIN_FORMATS[fmt_id]
    try:
        numeric = int(fmt_id)
    except (TypeError, ValueError):
        numeric = 0
    if 14 <= numeric <= 17:
        return "date", 0, False
    if 18 <= numeric <= 21:
        return "time", 0, False
    if numeric == 22:
        return "datetime", 0, False
    if 45 <= numeric <= 47:
        return "time", 0, False
    return "general", None, False


def _general_number(value: float) -> str:
    if value != value:  # NaN
        return ""
    if float(value).is_integer() and abs(value) < 1e15:
        return str(int(value))
    return "%.12g" % value


def _excel_datetime(raw: str):
    try:
        serial = float(raw)
    except (TypeError, ValueError):
        return None
    if serial < 0 or serial > 2958465:
        return None
    days = int(serial)
    fraction = serial - days
    base = date(1899, 12, 31) if days < 60 else date(1899, 12, 30)
    moment = base + timedelta(days=days)
    seconds = int(round(fraction * 86400))
    if seconds >= 86400:
        moment += timedelta(days=1)
        seconds -= 86400
    return moment, seconds


def _format_number(raw: str, fmt: tuple) -> str:
    kind, decimals, thousands = fmt
    if kind in ("date", "time", "datetime"):
        parsed = _excel_datetime(raw)
        if parsed is not None:
            moment, seconds = parsed
            hh, rem = divmod(seconds, 3600)
            mm, ss = divmod(rem, 60)
            if kind == "date":
                return moment.isoformat()
            clock = "%02d:%02d:%02d" % (hh, mm, ss) if ss else "%02d:%02d" % (hh, mm)
            if kind == "time":
                return clock
            return moment.isoformat() + " " + clock
        kind = "general"
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return raw or ""
    if kind == "percent":
        digits = decimals if decimals is not None else 2
        return ("%." + str(digits) + "f%%") % (value * 100)
    if kind == "number" and decimals is not None:
        if thousands:
            return ("{:,.%df}" % decimals).format(value)
        return ("%." + str(decimals) + "f") % value
    return _general_number(value)


def _xlsx_cell(cell, shared: list, custom: dict, xfs: list):
    cell_type = (cell.get("t") or "").strip()
    value = None
    formula = None
    inline = None
    for child in cell:
        tag = _local(child.tag)
        if tag == "v":
            value = child.text or ""
        elif tag == "f":
            formula = child.text or ""
        elif tag == "is":
            inline = child
    if cell_type == "inlineStr":
        text = "".join(
            node.text or "" for node in (inline.iter() if inline is not None else [])
            if _local(node.tag) == "t"
        )
        return {"text": text, "formula": formula} if (text or formula) else None
    if cell_type == "s":
        try:
            text = shared[int(value or 0)]
        except (ValueError, IndexError, TypeError):
            text = value or ""
        return {"text": text, "formula": formula} if (text or formula) else None
    if cell_type == "str":
        return {"text": value or "", "formula": formula} if (value or formula) else None
    if cell_type == "b":
        text = "TRUE" if (value or "").strip().lower() in ("1", "true") else "FALSE"
        return {"text": text, "formula": formula}
    if cell_type == "e":
        return {"text": value or "#N/A", "formula": formula}
    if value is None:
        return {"text": "", "formula": formula} if formula else None
    text = _format_number(value, _cell_format(cell.get("s"), custom, xfs))
    return {"text": text, "formula": formula} if (text or formula) else None


def _col_index(ref: str) -> int:
    match = re.match(r"([A-Za-z]+)", ref or "")
    if not match:
        return 0
    value = 0
    for ch in match.group(1).upper():
        value = value * 26 + (ord(ch) - 64)
    return max(0, value - 1)


def _col_letter(index: int) -> str:
    value = index + 1
    letters = ""
    while value:
        value, rem = divmod(value - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _read_sheet(zf: zipfile.ZipFile, target: str, shared: list, custom: dict,
                xfs: list) -> tuple[dict, list]:
    root = _xml(zf, target)
    rows: dict[int, dict] = {}
    sheet_data = _first(root, "sheetData")
    for row in _children(sheet_data, "row"):
        try:
            row_number = int(row.get("r") or 0)
        except (TypeError, ValueError):
            row_number = 0
        if not row_number:
            row_number = (max(rows) + 1) if rows else 1
        cells: dict[int, dict] = {}
        cursor = 0
        for cell in _children(row, "c"):
            ref = cell.get("r") or ""
            col = _col_index(ref) if ref else cursor
            cursor = col + 1
            if col >= MAX_SHEET_COLS:
                continue
            info = _xlsx_cell(cell, shared, custom, xfs)
            if info is not None:
                cells[col] = info
        if cells:
            rows[row_number] = cells
    merges = []
    for merge in _iter_desc(root, "mergeCell"):
        match = _PART_REF_RE.match((merge.get("ref") or "").strip())
        if not match:
            continue
        c1 = _col_index(match.group(1))
        r1 = int(match.group(2))
        c2 = _col_index(match.group(3))
        r2 = int(match.group(4))
        merges.append((min(r1, r2), min(c1, c2), max(r1, r2), max(c1, c2)))
    return rows, merges


def _render_sheet_table(rows: dict, merges: list) -> str:
    if not rows:
        return ""
    display = set(rows)
    for r1, _c1, r2, _c2 in merges:
        if r1 in display:
            for row_index in range(r1, r2 + 1):
                display.add(row_index)
    display = sorted(display)[:MAX_SHEET_ROWS]
    display_set = set(display)
    if not display:
        return ""

    cols = set()
    for row_index in display:
        cols.update(rows.get(row_index, {}))
    if not cols:
        return ""
    max_col = min(max(cols) + 1, MAX_SHEET_COLS)

    anchors: dict[tuple, tuple] = {}
    covered: set[tuple] = set()
    for r1, c1, r2, c2 in merges:
        if r1 not in display_set or c1 >= MAX_SHEET_COLS:
            continue
        r2 = min(r2, display[-1])
        cspan = min(c2, MAX_SHEET_COLS - 1) - c1 + 1
        rspan = sum(1 for row_index in display if r1 <= row_index <= r2)
        if cspan <= 0 or rspan <= 0:
            continue
        anchors[(r1, c1)] = (rspan, cspan)
        max_col = max(max_col, min(c1 + cspan, MAX_SHEET_COLS))
        for row_index in range(r1, r2 + 1):
            if row_index not in display_set:
                continue
            for col in range(c1, min(c2, MAX_SHEET_COLS - 1) + 1):
                if (row_index, col) != (r1, c1):
                    covered.add((row_index, col))

    def td(info: dict | None, attrs: str = "") -> str:
        if not info:
            return "<td" + attrs + "></td>"
        title = ""
        formula = info.get("formula") or ""
        if formula:
            formula_text = formula if formula.startswith("=") else "=" + formula
            title = ' title="' + _esc(formula_text) + '"'
        return "<td" + attrs + title + ">" + _esc(info.get("text") or "") + "</td>"

    out = ['<table class="doc-table">']
    out.append('<thead><tr><th class="row-no"></th>' + "".join(
        "<th>" + _col_letter(index) + "</th>" for index in range(max_col)
    ) + "</tr></thead><tbody>")
    for row_index in display:
        cells_html = []
        col = 0
        while col < max_col:
            if (row_index, col) in covered:
                col += 1
                continue
            attrs = ""
            span = 1
            if (row_index, col) in anchors:
                rspan, cspan = anchors[(row_index, col)]
                if cspan > 1:
                    attrs += ' colspan="%d"' % cspan
                if rspan > 1:
                    attrs += ' rowspan="%d"' % rspan
                span = cspan
            cells_html.append(td(rows.get(row_index, {}).get(col), attrs))
            col += span
        out.append('<tr><th class="row-no">' + str(row_index) + "</th>" + "".join(cells_html) + "</tr>")
    out.append("</tbody></table>")
    return "".join(out)


def xlsx_html(data: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(bytes(data))) as zf:
            shared = _shared_strings(zf)
            custom, xfs = _xlsx_styles(zf)
            sheets = _sheet_targets(zf)
            if not sheets:
                return None
            nav: list[str] = []
            sections: list[str] = []
            for index, (name, target) in enumerate(sheets[:MAX_SHEETS], 1):
                try:
                    rows, merges = _read_sheet(zf, target, shared, custom, xfs)
                except Exception:
                    continue
                table = _render_sheet_table(rows, merges)
                if not table:
                    continue
                sheet_id = "sheet-%d" % index
                nav.append('<a href="#' + sheet_id + '">' + _esc(name) + "</a>")
                sections.append(
                    '<section class="sheet" id="' + sheet_id + '"><h3>' + _esc(name) +
                    "</h3>" + table + "</section>"
                )
            if not sections:
                return None
            return '<nav class="sheet-tabs">' + "".join(nav) + "</nav>" + "".join(sections)
    except Exception:
        return None


# =========================================================== PPTX (PowerPoint) ==
def _sld_ratio(pres) -> tuple[float, str]:
    size = _first(pres, "sldSz")
    try:
        cx = int(_attr(size, "cx") or 0)
        cy = int(_attr(size, "cy") or 0)
    except (TypeError, ValueError):
        return 0.0, ""
    if cx <= 0 or cy <= 0:
        return 0.0, ""
    ratio = cx / float(cy)
    return ratio, "%.4f" % ratio


def _slide_parts(zf: zipfile.ZipFile, pres, rels: dict) -> list[str]:
    parts: list[str] = []
    sld_ids = _first(pres, "sldIdLst")
    for sld_id in _children(sld_ids, "sldId"):
        rid = _attr_ns(sld_id, REL_NS, "id")
        target = rels.get(rid, ("", ""))[1] if rid else ""
        if target:
            part = _resolve_part("ppt/presentation.xml", target)
            if part:
                parts.append(part)
    if parts:
        return parts
    fallback = [name for name in zf.namelist() if re.match(r"^ppt/slides/slide\d+\.xml$", name)]
    fallback.sort(key=lambda value: int(re.search(r"(\d+)", value.rsplit("/", 1)[-1]).group(1)))
    return fallback


def _pptx_run_fmt(rpr) -> dict:
    fmt: dict = {}
    if rpr is None:
        return fmt
    if (_attr(rpr, "b") or "").strip().lower() in ("1", "true"):
        fmt["bold"] = True
    if (_attr(rpr, "i") or "").strip().lower() in ("1", "true"):
        fmt["italic"] = True
    underline = (_attr(rpr, "u") or "").strip().lower()
    if underline and underline != "none":
        fmt["underline"] = True
    color = None
    for node in rpr.iter():
        if _local(node.tag) == "srgbClr":
            color = _hex_color(_attr(node, "val") or "")
            if color:
                break
    if color:
        fmt["color"] = color
    size = _attr(rpr, "sz")
    if size:
        try:
            points = int(size) / 100.0
        except (TypeError, ValueError):
            points = 0
        px = int(round(points * 4.0 / 3.0))
        if 6 <= px <= 200:
            fmt["size"] = px
    return fmt


def _pptx_para(p) -> tuple[str, bool]:
    ppr = _first(p, "pPr")
    bullet = bool(ppr is not None and (_first(ppr, "buChar") is not None or _first(ppr, "buAutoNum") is not None))
    parts: list[str] = []
    for child in p:
        tag = _local(child.tag)
        if tag == "r":
            text = ""
            fmt: dict = {}
            for node in child:
                node_tag = _local(node.tag)
                if node_tag == "t":
                    text += node.text or ""
                elif node_tag == "rPr":
                    fmt = _pptx_run_fmt(node)
            if text:
                parts.append(_apply_run_fmt(_esc(text), fmt))
        elif tag == "br":
            parts.append("<br>")
        elif tag == "fld":
            text = "".join(node.text or "" for node in child.iter() if _local(node.tag) == "t")
            if text:
                parts.append(_esc(text))
    return "".join(parts), bullet


def _pptx_text_body(tx_body, is_title: bool = False) -> list[tuple[str, str]]:
    """``[(kind, html)]`` where kind is h4/p/li, preserving paragraph order."""
    items: list[tuple[str, str]] = []
    title_pending = is_title
    for p in _children(tx_body, "p")[:MAX_SLIDE_PARAS]:
        text, bullet = _pptx_para(p)
        if not text.strip():
            continue
        if title_pending:
            items.append(("h4", text))
            title_pending = False
        elif bullet:
            items.append(("li", text))
        else:
            items.append(("p", text))
    return items


def _render_items(items: list[tuple[str, str]]) -> str:
    out: list[str] = []
    bullet_open = False
    for kind, text in items:
        if kind == "li":
            if not bullet_open:
                out.append("<ul>")
                bullet_open = True
            out.append("<li>" + text + "</li>")
            continue
        if bullet_open:
            out.append("</ul>")
            bullet_open = False
        if kind == "h4":
            out.append("<h4>" + text + "</h4>")
        else:
            out.append("<p>" + text + "</p>")
    if bullet_open:
        out.append("</ul>")
    return "".join(out)


def _pptx_shape(sp, media: _Media) -> str:
    nv_sp_pr = _first(sp, "nvSpPr")
    nv_pr = _first(nv_sp_pr, "nvPr") if nv_sp_pr is not None else None
    ph = _first(nv_pr, "ph") if nv_pr is not None else None
    ph_type = ((_attr(ph, "type") or "").strip().lower()) if ph is not None else ""
    tx_body = _first(sp, "txBody")
    if tx_body is None:
        return ""
    return _render_items(_pptx_text_body(tx_body, ph_type in ("title", "ctrTitle")))


def _pptx_pic(pic, part: str, ctx: "_PptxCtx") -> str:
    blip = None
    for node in pic.iter():
        if _local(node.tag) == "blip":
            blip = node
            break
    rid = _attr(blip, "embed") if blip is not None else None
    target = ctx.rels.get(rid, ("", ""))[1] if rid else ""
    if not target:
        return '<span class="doc-note">[图片无法显示]</span>'
    width = height = 0
    for node in pic.iter():
        tag = _local(node.tag)
        if tag == "ext":
            cx = _attr(node, "cx")
            cy = _attr(node, "cy")
            if cx and cy:
                width = _emu_to_px(cx)
                height = _emu_to_px(cy)
                break
    return _image_html(ctx.media, _resolve_part(part, target), width, height)


def _pptx_cell_bold(tc) -> bool:
    found = False
    for rpr in _iter_desc(tc, "rPr"):
        found = True
        if (_attr(rpr, "b") or "").strip().lower() not in ("1", "true"):
            return False
    return found


def _pptx_table(tbl) -> str:
    rows = []
    for tr in _children(tbl, "tr"):
        cells = []
        for tc in _children(tr, "tc"):
            body = _first(tc, "txBody")
            lines = []
            for p in _children(body, "p"):
                text, _bullet = _pptx_para(p)
                if text.strip():
                    lines.append(text)
            cells.append({"html": "<br>".join(lines), "bold": _pptx_cell_bold(tc)})
        if cells:
            rows.append(cells)
    if not rows:
        return ""
    first = rows[0]
    header = bool(first) and all(cell["bold"] for cell in first if cell["html"].strip())
    out = ['<table class="doc-table">']
    if header:
        out.append("<thead><tr>" + "".join("<th>" + cell["html"] + "</th>" for cell in first) + "</tr></thead>")
        body_rows = rows[1:]
    else:
        body_rows = rows
    out.append("<tbody>")
    for row in body_rows:
        out.append("<tr>" + "".join("<td>" + cell["html"] + "</td>" for cell in row) + "</tr>")
    out.append("</tbody></table>")
    return "".join(out)


class _PptxCtx:
    __slots__ = ("part", "rels", "media")

    def __init__(self, part: str, rels: dict, media: _Media):
        self.part = part
        self.rels = rels
        self.media = media


def _pptx_slide(zf: zipfile.ZipFile, part: str, media: _Media) -> str:
    root = _xml(zf, part)
    ctx = _PptxCtx(part, _rels(zf, part), media)
    c_sld = _first(root, "cSld")
    tree = _first(c_sld, "spTree") if c_sld is not None else None
    out: list[str] = []

    def walk(node) -> None:
        for child in node:
            tag = _local(child.tag)
            if tag == "sp":
                rendered = _pptx_shape(child, media)
                if rendered:
                    out.append(rendered)
            elif tag == "pic":
                out.append(_pptx_pic(child, part, ctx))
            elif tag == "graphicFrame":
                tbl = None
                for node2 in child.iter():
                    if _local(node2.tag) == "tbl":
                        tbl = node2
                        break
                if tbl is not None:
                    table = _pptx_table(tbl)
                    if table:
                        out.append(table)
            elif tag in ("grpSp", "spTree"):
                walk(child)
            elif tag == "AlternateContent":
                for node2 in child.iter():
                    inner_tag = _local(node2.tag)
                    if inner_tag == "sp":
                        rendered = _pptx_shape(node2, media)
                        if rendered:
                            out.append(rendered)
                        break
                    if inner_tag == "pic":
                        out.append(_pptx_pic(node2, part, ctx))
                        break

    if tree is not None:
        walk(tree)
    return "".join(out)


def pptx_html(data: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(bytes(data))) as zf:
            pres = _xml(zf, "ppt/presentation.xml")
            rels = _rels(zf, "ppt/presentation.xml")
            _ratio, ratio_text = _sld_ratio(pres)
            parts = _slide_parts(zf, pres, rels)
            if not parts:
                return None
            media = _Media(zf)
            out: list[str] = []
            for index, part in enumerate(parts[:MAX_SLIDES], 1):
                try:
                    body = _pptx_slide(zf, part, media)
                except Exception:
                    body = ""
                attr = ' data-aspect="' + ratio_text + '"' if ratio_text else ""
                out.append(
                    '<section class="slide"' + attr + '><h3>幻灯片 ' + str(index) +
                    "</h3>" + body + "</section>"
                )
            return "".join(out) or None
    except Exception:
        return None


# ============================================================= ODF (LibreOffice) ==
def _odf_length(value) -> int:
    match = re.match(r"^\s*([0-9.]+)\s*(cm|mm|in|pt|pc|px)?", value or "")
    if not match:
        return 0
    try:
        number = float(match.group(1))
    except ValueError:
        return 0
    unit = (match.group(2) or "px").lower()
    factor = {"px": 1.0, "cm": 96 / 2.54, "mm": 96 / 25.4, "in": 96.0,
              "pt": 96 / 72.0, "pc": 16.0}.get(unit, 1.0)
    px = int(round(number * factor))
    return px if 0 < px < 20000 else 0


def _odf_auto_styles(root) -> dict:
    styles: dict[str, dict] = {}
    automatic = _first(root, "automatic-styles")
    for style in _children(automatic, "style"):
        name = _attr(style, "name")
        if not name:
            continue
        fmt: dict = {}
        props = _first(style, "text-properties")
        if props is not None:
            weight = (_attr(props, "font-weight") or "").strip().lower()
            if weight in ("bold", "600", "700", "800", "900"):
                fmt["bold"] = True
            slant = (_attr(props, "font-style") or "").strip().lower()
            if slant == "italic":
                fmt["italic"] = True
            underline = (_attr(props, "text-underline-style") or "").strip().lower()
            if underline and underline != "none":
                fmt["underline"] = True
            color = _hex_color(_attr(props, "color") or "")
            if color:
                fmt["color"] = color
            size = _odf_length(_attr(props, "font-size"))
            if size and 6 <= size <= 200:
                fmt["size"] = size
        styles[name] = fmt
    return styles


def _odf_inline(node, ctx: dict) -> str:
    styles = ctx["styles"]
    media = ctx["media"]
    out: list[str] = []
    if node.text:
        out.append(_esc(node.text))
    for child in node:
        tag = _local(child.tag)
        piece = ""
        if tag == "s":
            try:
                count = int(_attr(child, "c") or 1)
            except (TypeError, ValueError):
                count = 1
            piece = " " * max(1, count)
        elif tag == "tab":
            piece = "\t"
        elif tag == "line-break":
            piece = "<br>"
        elif tag == "a":
            href = _safe_url(_attr(child, "href") or _attr_ns(child, XLINK_NS, "href") or "")
            inner = _odf_inline(child, ctx)
            if href:
                piece = ('<a href="' + _esc(href) + '" target="_blank" rel="noopener noreferrer">' +
                         inner + "</a>")
            else:
                piece = inner
        elif tag == "span":
            inner = _odf_inline(child, ctx)
            fmt = styles.get(_attr(child, "style-name") or "") or {}
            piece = _apply_run_fmt(inner, fmt)
        elif tag == "image":
            piece = _odf_image(child, media)
        elif tag == "frame":
            piece = _odf_frame_html(child, ctx)
        elif tag in ("note", "annotation"):
            piece = ""
        else:
            piece = _odf_inline(child, ctx)
        if piece:
            out.append(piece)
        if child.tail:
            out.append(_esc(child.tail))
    return "".join(out)


def _odf_image(node, media: _Media) -> str:
    href = _attr(node, "href") or _attr_ns(node, XLINK_NS, "href") or ""
    target = href.strip()
    if not target or target.lower().startswith(("http:", "https:", "data:")):
        return ""
    return _image_html(media, _resolve_part("", target))


def _odf_frame_html(frame, ctx: dict) -> str:
    image = _first(frame, "image")
    if image is not None:
        href = _attr(image, "href") or _attr_ns(image, XLINK_NS, "href") or ""
        if not href or href.lower().startswith(("http:", "https:")):
            return ""
        part = _resolve_part("", href)
        width = _odf_length(_attr(frame, "width"))
        height = _odf_length(_attr(frame, "height"))
        return _image_html(ctx["media"], part, width, height)
    text_box = _first(frame, "text-box")
    if text_box is not None:
        return _odf_blocks(text_box, ctx)
    return ""


def _odf_blocks(container, ctx: dict) -> str:
    out: list[str] = []
    count = 0
    for child in container:
        if count >= MAX_BLOCKS:
            break
        count += 1
        tag = _local(child.tag)
        if tag == "h":
            try:
                level = int(_attr(child, "outline-level") or 1)
            except (TypeError, ValueError):
                level = 1
            level = min(4, max(1, level))
            inner = _odf_inline(child, ctx)
            if inner.strip():
                out.append("<h%d>%s</h%d>" % (level, inner, level))
        elif tag == "p":
            inner = _odf_inline(child, ctx)
            if inner.strip():
                out.append("<p>" + inner + "</p>")
            if any(_local(node.tag) == "soft-page-break" for node in child.iter()):
                out.append('<hr class="doc-page-break">')
        elif tag == "list":
            out.append(_odf_list(child, ctx))
        elif tag == "table":
            out.append(_odf_table(child, ctx))
        elif tag == "section":
            out.append(_odf_blocks(child, ctx))
        elif tag == "frame":
            out.append(_odf_frame_html(child, ctx))
        elif tag == "soft-page-break":
            out.append('<hr class="doc-page-break">')
        elif tag in ("table-of-content", "index-body"):
            out.append(_odf_blocks(child, ctx))
    return "".join(out)


def _odf_list(node, ctx: dict) -> str:
    style_name = (_attr(node, "style-name") or "").lower()
    tag = "ol" if any(key in style_name for key in ("number", "ordered", "num")) else "ul"
    items: list[str] = []
    for item in _children(node, "list-item"):
        parts: list[str] = []
        for child in item:
            child_tag = _local(child.tag)
            if child_tag == "p":
                inner = _odf_inline(child, ctx)
                if inner.strip():
                    parts.append(inner)
            elif child_tag == "list":
                parts.append(_odf_list(child, ctx))
            elif child_tag == "h":
                parts.append(_odf_inline(child, ctx))
        if parts:
            items.append("<li>" + "".join(parts) + "</li>")
    return "<" + tag + ">" + "".join(items) + "</" + tag + ">"


def _odf_table(table, ctx: dict) -> str:
    rows = []
    header_rows = []

    def collect(node) -> None:
        for child in node:
            tag = _local(child.tag)
            if tag == "table-row":
                rows.append(child)
            elif tag == "table-header-rows":
                header_rows.extend(_children(child, "table-row"))
            elif tag in ("table-rows", "table-row-group", "table-header-columns"):
                collect(child)

    collect(table)
    if not rows and not header_rows:
        return ""

    def row_html(row) -> str:
        cells_html = []
        columns = 0
        for cell in row:
            tag = _local(cell.tag)
            if tag == "covered-table-cell":
                continue
            if tag != "table-cell":
                continue
            try:
                colspan = max(1, int(_attr(cell, "number-columns-spanned") or 1))
            except (TypeError, ValueError):
                colspan = 1
            try:
                rowspan = max(1, int(_attr(cell, "number-rows-spanned") or 1))
            except (TypeError, ValueError):
                rowspan = 1
            try:
                repeat = max(1, int(_attr(cell, "number-columns-repeated") or 1))
            except (TypeError, ValueError):
                repeat = 1
            if repeat > 1:
                colspan *= repeat
            if columns >= MAX_SHEET_COLS:
                break
            attrs = ""
            if colspan > 1:
                attrs += ' colspan="%d"' % min(colspan, MAX_SHEET_COLS)
            if rowspan > 1:
                attrs += ' rowspan="%d"' % min(rowspan, MAX_SHEET_ROWS)
            cells_html.append("<td" + attrs + ">" + _odf_blocks(cell, ctx) + "</td>")
            columns += colspan
        return "<tr>" + "".join(cells_html) + "</tr>"

    out = ['<table class="doc-table">']
    if header_rows:
        out.append("<thead>" + "".join(row_html(row) for row in header_rows[:MAX_SHEET_ROWS]) +
                   "</thead>")
    out.append("<tbody>")
    for row in rows[:MAX_SHEET_ROWS]:
        out.append(row_html(row))
    out.append("</tbody></table>")
    return "".join(out)


def _odf_sheet_name(table) -> str:
    name = _attr(table, "name") or ""
    return name or "Sheet"


def _odf_spreadsheet(container, ctx: dict) -> str:
    nav: list[str] = []
    sections: list[str] = []
    tables = [child for child in container if _local(child.tag) == "table"][:MAX_SHEETS]
    for index, table in enumerate(tables, 1):
        rendered = _odf_table(table, ctx)
        if not rendered:
            continue
        sheet_id = "sheet-%d" % index
        name = _odf_sheet_name(table)
        nav.append('<a href="#' + sheet_id + '">' + _esc(name) + "</a>")
        sections.append(
            '<section class="sheet" id="' + sheet_id + '"><h3>' + _esc(name) +
            "</h3>" + rendered + "</section>"
        )
    if not sections:
        return ""
    return '<nav class="sheet-tabs">' + "".join(nav) + "</nav>" + "".join(sections)


def _odf_presentation(container, ctx: dict) -> str:
    out: list[str] = []
    pages = [child for child in container if _local(child.tag) == "page"][:MAX_SLIDES]
    for index, page in enumerate(pages, 1):
        out.append(
            '<section class="slide"><h3>幻灯片 ' + str(index) + "</h3>" +
            _odf_blocks(page, ctx) + "</section>"
        )
    return "".join(out)


def odf_html(data: bytes) -> str | None:
    try:
        with zipfile.ZipFile(io.BytesIO(bytes(data))) as zf:
            root = _xml(zf, "content.xml")
            body = _first(root, "body")
            if body is None:
                return None
            ctx = {"media": _Media(zf), "styles": _odf_auto_styles(root)}
            container = None
            kind = ""
            for child in body:
                tag = _local(child.tag)
                if tag in ("text", "spreadsheet", "presentation"):
                    container = child
                    kind = tag
                    break
            if container is None:
                return None
            if kind == "text":
                rendered = _odf_blocks(container, ctx)
            elif kind == "spreadsheet":
                rendered = _odf_spreadsheet(container, ctx)
            else:
                rendered = _odf_presentation(container, ctx)
            return rendered or None
    except Exception:
        return None


# ================================================================= entry point ==
def render(kind: str, data: bytes) -> str | None:
    """Render an Office/ODF document as a safe HTML fragment (or ``None``)."""
    try:
        if not data or not isinstance(data, (bytes, bytearray)):
            return None
        kind = (kind or "").strip().lower()
        if kind == "docx":
            rendered = docx_html(bytes(data))
        elif kind == "xlsx":
            rendered = xlsx_html(bytes(data))
        elif kind == "pptx":
            rendered = pptx_html(bytes(data))
        elif kind in ("odt", "ods", "odp"):
            rendered = odf_html(bytes(data))
        else:
            return None
        if not rendered:
            return None
        if len(rendered) > MAX_HTML_CHARS:
            cut = rendered.rfind("</", 0, MAX_HTML_CHARS)
            rendered = rendered[:cut if cut > 0 else MAX_HTML_CHARS]
            rendered += '<p class="doc-note">内容过大，预览已截断。</p>'
        return rendered
    except Exception:
        return None
