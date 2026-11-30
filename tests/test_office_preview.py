"""Office preview renderer tests with hand-built OOXML/ODF fixtures.

The production console only has the Python standard library, so
``backend/office_preview.py`` parses DOCX/XLSX/PPTX/ODF itself.  These fixtures
are assembled with ``zipfile`` right here (no Word/LibreOffice needed) and
cover the features the real repository documents use: headings, inline
formatting, hyperlinks, images, numbered/bulleted lists, merged table cells,
page breaks, multi-sheet workbooks with number formats, slide decks and ODF.

Run: "C:\\Program Files\\Python312\\python.exe" tests\\test_office_preview.py
"""
from __future__ import annotations

import base64
import io
import os
import sys
import time
import zipfile
import xml.etree.ElementTree as ET

BACKEND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backend")
sys.path.insert(0, BACKEND)

import office_preview  # noqa: E402

FAILS: list[str] = []

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
PIC_NS = "http://schemas.openxmlformats.org/drawingml/2006/picture"

# Smallest valid 1x1 transparent PNG.
PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def check(name: str, ok: bool, detail="") -> None:
    print(("PASS  " if ok else "FAIL  ") + name + (("  [" + str(detail) + "]") if detail else ""))
    if not ok:
        FAILS.append(name)


def make_zip(parts: dict) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, payload in parts.items():
            zf.writestr(name, payload)
    return buffer.getvalue()


def assert_no_active_markup(tag: str, html: str) -> None:
    check(tag + "：无 script 标签", "<script" not in html.lower())
    check(tag + "：无 style 标签", "<style" not in html.lower())
    check(tag + "：无 javascript: 链接", "javascript:" not in html.lower())


# ============================================================== DOCX fixture ==
DOCX_DOCUMENT = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="%s" xmlns:r="%s" xmlns:wp="%s" xmlns:a="%s" xmlns:pic="%s">
 <w:body>
  <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>第一章 标题</w:t></w:r></w:p>
  <w:p><w:pPr><w:pStyle w:val="Title"/></w:pPr><w:r><w:t>文档总标题</w:t></w:r></w:p>
  <w:p><w:pPr><w:pStyle w:val="1"/></w:pPr><w:r><w:t>二级标题</w:t></w:r></w:p>
  <w:p>
   <w:r><w:rPr><w:b/></w:rPr><w:t>粗体文本</w:t></w:r>
   <w:r><w:rPr><w:i/></w:rPr><w:t>斜体文本</w:t></w:r>
   <w:r><w:rPr><w:u w:val="single"/></w:rPr><w:t>下划线文本</w:t></w:r>
   <w:r><w:rPr><w:strike/></w:rPr><w:t>删除线文本</w:t></w:r>
   <w:r><w:rPr><w:color w:val="FF0000"/><w:highlight w:val="yellow"/>
     <w:sz w:val="28"/><w:vertAlign w:val="superscript"/></w:rPr><w:t>格式文本</w:t></w:r>
  </w:p>
  <w:p><w:hyperlink r:id="rIdLink"><w:r><w:t>示例官网</w:t></w:r></w:hyperlink></w:p>
  <w:p><w:hyperlink r:id="rIdBadLink"><w:r><w:t>危险链接文字</w:t></w:r></w:hyperlink></w:p>
  <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>有序第一项</w:t></w:r></w:p>
  <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>有序第二项</w:t></w:r></w:p>
  <w:p><w:pPr><w:numPr><w:ilvl w:val="1"/><w:numId w:val="1"/></w:numPr></w:pPr><w:r><w:t>子级项目</w:t></w:r></w:p>
  <w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="2"/></w:numPr></w:pPr><w:r><w:t>无序项目</w:t></w:r></w:p>
  <w:p>
   <w:r><w:drawing><wp:inline><wp:extent cx="1905000" cy="952500"/>
    <a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">
     <pic:pic><pic:blipFill><a:blip r:embed="rIdImage"/></pic:blipFill></pic:pic>
    </a:graphicData></a:graphic></wp:inline></w:drawing></w:r>
  </w:p>
  <w:p>
   <w:r><w:drawing><wp:inline><wp:extent cx="952500" cy="952500"/>
    <a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">
     <pic:pic><pic:blipFill><a:blip r:embed="rIdSvg"/></pic:blipFill></pic:pic>
    </a:graphicData></a:graphic></wp:inline></w:drawing></w:r>
  </w:p>
  <w:p/>
  <w:tbl>
   <w:tr><w:trPr><w:tblHeader/></w:trPr>
    <w:tc><w:tcPr><w:gridSpan w:val="2"/><w:shd w:val="clear" w:fill="D9E2F3"/></w:tcPr>
     <w:p><w:r><w:rPr><w:b/></w:rPr><w:t>跨列表头</w:t></w:r></w:p></w:tc>
   </w:tr>
   <w:tr>
    <w:tc><w:tcPr><w:vMerge w:val="restart"/></w:tcPr>
     <w:p><w:r><w:t>单元格唯一文本</w:t></w:r></w:p></w:tc>
    <w:tc><w:p><w:r><w:t>行一列二</w:t></w:r></w:p></w:tc>
   </w:tr>
   <w:tr>
    <w:tc><w:tcPr><w:vMerge/></w:tcPr><w:p/></w:tc>
    <w:tc><w:p><w:r><w:t>行二列二</w:t></w:r></w:p></w:tc>
   </w:tr>
  </w:tbl>
  <w:tbl>
   <w:tr><w:tc><w:p><w:r><w:rPr><w:b/></w:rPr><w:t>全加粗表头</w:t></w:r></w:p></w:tc></w:tr>
   <w:tr><w:tc><w:p><w:r><w:t>普通数据</w:t></w:r></w:p></w:tc></w:tr>
  </w:tbl>
  <w:p><w:r><w:t>表格后段落</w:t></w:r></w:p>
  <w:p><w:r><w:br w:type="page"/></w:r></w:p>
  <w:p><w:r><w:t>&lt;script&gt;alert("xss")&lt;/script&gt;</w:t></w:r></w:p>
  <w:p><w:r><w:t>换行前</w:t></w:r><w:r><w:br/><w:t>换行后</w:t></w:r></w:p>
  <w:sectPr/>
 </w:body>
</w:document>
""" % (W_NS, R_NS, WP_NS, A_NS, PIC_NS)

DOCX_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="%s">
 <w:style w:type="paragraph" w:styleId="Heading1">
  <w:name w:val="heading 1"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>
 <w:style w:type="paragraph" w:styleId="1">
  <w:name w:val="标题 2"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr></w:style>
 <w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/></w:style>
</w:styles>
""" % W_NS

DOCX_NUMBERING = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:numbering xmlns:w="%s">
 <w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:numFmt w:val="decimal"/></w:lvl></w:abstractNum>
 <w:abstractNum w:abstractNumId="1"><w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/></w:lvl></w:abstractNum>
 <w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>
 <w:num w:numId="2"><w:abstractNumId w:val="1"/></w:num>
</w:numbering>
""" % W_NS

DOCX_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Id="rIdLink" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
   Target="https://example.com/page" TargetMode="External"/>
 <Relationship Id="rIdBadLink" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
   Target="javascript:alert(1)" TargetMode="External"/>
 <Relationship Id="rIdImage" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
   Target="media/image1.png"/>
 <Relationship Id="rIdSvg" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
   Target="media/image2.svg"/>
</Relationships>
"""


def make_docx() -> bytes:
    return make_zip({
        "word/document.xml": DOCX_DOCUMENT,
        "word/_rels/document.xml.rels": DOCX_RELS,
        "word/styles.xml": DOCX_STYLES,
        "word/numbering.xml": DOCX_NUMBERING,
        "word/media/image1.png": PNG_BYTES,
        "word/media/image2.svg": b'<svg xmlns="http://www.w3.org/2000/svg"/>',
    })


# ============================================================== XLSX fixture ==
XLSX_WORKBOOK = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="%s">
 <sheets>
  <sheet name="数据" sheetId="1" r:id="rId1"/>
  <sheet name="汇总" sheetId="2" r:id="rId2"/>
 </sheets>
</workbook>
""" % R_NS

XLSX_WORKBOOK_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
   Target="worksheets/sheet1.xml"/>
 <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
   Target="worksheets/sheet2.xml"/>
 <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles"
   Target="styles.xml"/>
</Relationships>
"""

XLSX_SHARED = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="12" uniqueCount="12">
 <si><t>名称</t></si><si><t>数量</t></si><si><t>项目甲</t></si><si><t>合并标题</t></si>
 <si><t>末行</t></si><si><t>汇总项</t></si><si><t>金额</t></si><si><t>日期</t></si>
 <si><t>百分比</t></si><si><t>千分位</t></si><si><t>公式</t></si><si><t>坏值</t></si>
</sst>
"""

XLSX_STYLES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
 <numFmts count="1"><numFmt numFmtId="164" formatCode="yyyy-mm-dd hh:mm"/></numFmts>
 <cellXfs count="6">
  <xf numFmtId="0"/><xf numFmtId="14"/><xf numFmtId="10"/>
  <xf numFmtId="4"/><xf numFmtId="164"/><xf numFmtId="2"/>
 </cellXfs>
</styleSheet>
"""

XLSX_SHEET1 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
 <sheetData>
  <row r="1">
   <c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c><c r="C1" t="s"><v>7</v></c>
   <c r="D1" t="s"><v>8</v></c><c r="E1" t="s"><v>9</v></c><c r="F1" t="s"><v>10</v></c>
   <c r="G1" t="s"><v>11</v></c>
  </row>
  <row r="2">
   <c r="A2" t="s"><v>2</v></c><c r="B2"><v>42</v></c><c r="C2" s="1"><v>45000</v></c>
   <c r="D2" s="2"><v>0.125</v></c><c r="E2" s="3"><v>1234567.891</v></c>
   <c r="F2"><f>B2*2</f><v>84</v></c><c r="G2" t="e"><v>#N/A</v></c>
   <c r="H2" s="4"><v>45000.75</v></c><c r="I2" s="5"><v>3.14159</v></c>
  </row>
  <row r="3">
   <c r="A3" t="s"><v>3</v></c><c r="C3" t="inlineStr"><is><t>内联文本</t></is></c>
   <c r="I3" t="b"><v>1</v></c>
  </row>
  <row r="4"/>
  <row r="5"/>
  <row r="6"><c r="A6" t="s"><v>4</v></c></row>
 </sheetData>
 <mergeCells count="1"><mergeCell ref="A3:B4"/></mergeCells>
</worksheet>
"""

XLSX_SHEET2 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
 <sheetData>
  <row r="1"><c r="A1" t="s"><v>5</v></c><c r="B1" t="s"><v>6</v></c></row>
  <row r="2"><c r="A2" t="inlineStr"><is><t>合计</t></is></c><c r="B2"><v>100.5</v></c></row>
 </sheetData>
</worksheet>
"""


def make_xlsx() -> bytes:
    return make_zip({
        "xl/workbook.xml": XLSX_WORKBOOK,
        "xl/_rels/workbook.xml.rels": XLSX_WORKBOOK_RELS,
        "xl/sharedStrings.xml": XLSX_SHARED,
        "xl/styles.xml": XLSX_STYLES,
        "xl/worksheets/sheet1.xml": XLSX_SHEET1,
        "xl/worksheets/sheet2.xml": XLSX_SHEET2,
    })


# ============================================================== PPTX fixture ==
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"

PPTX_PRESENTATION = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:presentation xmlns:p="%s" xmlns:a="%s" xmlns:r="%s">
 <p:sldSz cx="12192000" cy="6858000"/>
 <p:sldIdLst><p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId3"/></p:sldIdLst>
</p:presentation>
""" % (P_NS, A_NS, R_NS)

PPTX_PRESENTATION_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
   Target="slides/slide1.xml"/>
 <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide"
   Target="slides/slide2.xml"/>
</Relationships>
"""

PPTX_SLIDE = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:p="%s" xmlns:a="%s" xmlns:r="%s">
 <p:cSld><p:spTree>
  <p:sp><p:nvSpPr><p:cNvPr id="2" name="标题 1"/><p:cNvSpPr/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>
   <p:txBody><a:bodyPr/><a:p><a:r><a:rPr lang="zh-CN"/><a:t>季度汇报</a:t></a:r></a:p></p:txBody>
  </p:sp>
  <p:sp><p:nvSpPr><p:cNvPr id="3" name="正文"/><p:cNvSpPr/><p:nvPr><p:ph idx="1"/></p:nvPr></p:nvSpPr>
   <p:txBody><a:bodyPr/>
    <a:p><a:pPr><a:buChar char="&#8226;"/></a:pPr><a:r><a:t>第一点</a:t></a:r></a:p>
    <a:p><a:pPr><a:buChar char="&#8226;"/></a:pPr><a:r><a:rPr b="1"/><a:t>重点内容</a:t></a:r></a:p>
    <a:p><a:r><a:rPr sz="2400"><a:solidFill><a:srgbClr val="FF0000"/></a:solidFill></a:rPr>
      <a:t>红色大字</a:t></a:r></a:p>
   </p:txBody>
  </p:sp>
  <p:pic><p:nvPicPr><p:cNvPr id="4" name="图片"/><p:cNvPicPr/><p:nvPr/></p:nvPicPr>
   <p:blipFill><a:blip r:embed="rIdImg"/></p:blipFill>
   <p:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="914400" cy="685800"/></a:xfrm></p:spPr>
  </p:pic>
  <p:graphicFrame>
   <p:nvGraphicFramePr><p:cNvPr id="5" name="表格"/><p:cNvGraphicFramePr/></p:nvGraphicFramePr>
   <p:xfrm/><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table">
    <a:tbl>
     <a:tr><a:tc><a:txBody><a:bodyPr/><a:p><a:r><a:rPr b="1"/><a:t>表头</a:t></a:r></a:p></a:txBody></a:tc>
           <a:tc><a:txBody><a:bodyPr/><a:p><a:r><a:rPr b="1"/><a:t>数值</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
     <a:tr><a:tc><a:txBody><a:bodyPr/><a:p><a:r><a:t>甲</a:t></a:r></a:p></a:txBody></a:tc>
           <a:tc><a:txBody><a:bodyPr/><a:p><a:r><a:t>1</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
    </a:tbl>
   </a:graphicData></a:graphic>
  </p:graphicFrame>
 </p:spTree></p:cSld>
</p:sld>
""" % (P_NS, A_NS, R_NS)

PPTX_SLIDE_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Id="rIdImg" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"
   Target="../media/image1.png"/>
</Relationships>
"""


PPTX_SLIDE2 = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:p="%s" xmlns:a="%s" xmlns:r="%s">
 <p:cSld><p:spTree>
  <p:sp><p:nvSpPr><p:cNvPr id="2" name="标题 2"/><p:cNvSpPr/><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>
   <p:txBody><a:bodyPr/><a:p><a:r><a:t>第二页标题</a:t></a:r></a:p></p:txBody>
  </p:sp>
 </p:spTree></p:cSld>
</p:sld>
""" % (P_NS, A_NS, R_NS)


def make_pptx() -> bytes:
    return make_zip({
        "ppt/presentation.xml": PPTX_PRESENTATION,
        "ppt/_rels/presentation.xml.rels": PPTX_PRESENTATION_RELS,
        "ppt/slides/slide1.xml": PPTX_SLIDE,
        "ppt/slides/_rels/slide1.xml.rels": PPTX_SLIDE_RELS,
        "ppt/slides/slide2.xml": PPTX_SLIDE2,
        "ppt/media/image1.png": PNG_BYTES,
    })


# =============================================================== ODF fixtures ==
ODF_NS = (
    'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
    'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
    'xmlns:style="urn:oasis:names:tc:opendocument:xmlns:style:1.0" '
    'xmlns:fo="urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0" '
    'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0" '
    'xmlns:xlink="http://www.w3.org/1999/xlink"'
)

ODT_CONTENT = """<?xml version="1.0" encoding="UTF-8"?>
<office:document-content %s office:version="1.3">
 <office:automatic-styles>
  <style:style style:name="T1" style:family="text">
   <style:text-properties fo:font-weight="bold" fo:font-style="italic"/></style:style>
 </office:automatic-styles>
 <office:body><office:text>
  <text:h text:outline-level="1">文档标题</text:h>
  <text:p>普通段落 <text:span text:style-name="T1">强调文字</text:span> 结束</text:p>
  <text:list>
   <text:list-item><text:p>列表第一项</text:p></text:list-item>
   <text:list-item><text:p>列表第二项</text:p></text:list-item>
  </text:list>
  <table:table table:name="数据表">
   <table:table-header-rows>
    <table:table-row>
     <table:table-cell><text:p>列A</text:p></table:table-cell>
     <table:table-cell><text:p>列B</text:p></table:table-cell>
    </table:table-row>
   </table:table-header-rows>
   <table:table-row>
    <table:table-cell><text:p>1</text:p></table:table-cell>
    <table:table-cell><text:p>2</text:p></table:table-cell>
   </table:table-row>
  </table:table>
  <text:p><draw:frame svg:width="2cm" svg:height="1.5cm">
   <draw:image xlink:href="Pictures/pic.png"/></draw:frame></text:p>
  <text:p><text:a xlink:href="https://example.com/odf">外部链接</text:a></text:p>
  <text:p>&lt;script&gt;alert("x")&lt;/script&gt;</text:p>
  <text:p><text:soft-page-break/>分页之后</text:p>
 </office:text></office:body>
</office:document-content>
""" % ODF_NS

ODS_CONTENT = """<?xml version="1.0" encoding="UTF-8"?>
<office:document-content %s office:version="1.3">
 <office:body><office:spreadsheet>
  <table:table table:name="表一">
   <table:table-row>
    <table:table-cell><text:p>A</text:p></table:table-cell>
    <table:table-cell><text:p>B</text:p></table:table-cell>
   </table:table-row>
   <table:table-row>
    <table:table-cell><text:p>1</text:p></table:table-cell>
    <table:table-cell><text:p>2</text:p></table:table-cell>
   </table:table-row>
  </table:table>
 </office:spreadsheet></office:body>
</office:document-content>
""" % ODF_NS

ODP_CONTENT = """<?xml version="1.0" encoding="UTF-8"?>
<office:document-content %s office:version="1.3">
 <office:body><office:presentation>
  <draw:page draw:name="第一页">
   <draw:frame><draw:text-box>
     <text:p>第一页标题</text:p><text:p>第一页正文</text:p>
   </draw:text-box></draw:frame>
  </draw:page>
  <draw:page draw:name="第二页">
   <draw:frame><draw:text-box><text:p>第二页标题</text:p></draw:text-box></draw:frame>
  </draw:page>
 </office:presentation></office:body>
</office:document-content>
""" % ODF_NS


def make_odf(content: str, extra: dict | None = None) -> bytes:
    parts = {"content.xml": content}
    if extra:
        parts.update(extra)
    return make_zip(parts)


# =================================================================== tests ====
def test_docx() -> None:
    data = make_docx()
    html = office_preview.render("docx", data)
    check("docx：可渲染", bool(html))
    if not html:
        return
    assert_no_active_markup("docx", html)

    check("docx：Heading1 样式输出 h1", "<h1>第一章 标题</h1>" in html)
    check("docx：Title 样式输出 h1", "<h1>文档总标题</h1>" in html)
    check("docx：中文『标题 2』样式输出 h2", "<h2>二级标题</h2>" in html)

    check("docx：粗体", "<strong>粗体文本</strong>" in html)
    check("docx：斜体", "<em>斜体文本</em>" in html)
    check("docx：下划线", "<u>下划线文本</u>" in html)
    check("docx：删除线", "<s>删除线文本</s>" in html)
    check("docx：上标", "<sup>格式文本</sup>" in html or ("格式文本" in html and "<sup>" in html))
    check("docx：字体颜色", "color:#ff0000" in html)
    check("docx：高亮底色", "background:#ffff00" in html)
    check("docx：字号", "font-size:19px" in html,
          html[html.find("格式文本") - 200: html.find("格式文本") + 20])

    check("docx：超链接保留 http", '<a href="https://example.com/page"' in html)
    check("docx：javascript 链接被丢弃但保留文字",
          "危险链接文字" in html and "javascript:" not in html.lower())

    ordered = html.find("<ol>")
    unordered = html.find("<ul>")
    check("docx：有序列表 <ol>", ordered >= 0)
    check("docx：无序列表 <ul>", unordered >= 0)
    check("docx：列表项内容", "有序第一项" in html and "无序项目" in html)
    check("docx：ilvl 嵌套列表",
          "<li>有序第二项<ul><li>子级项目</li></ul></li>" in html)

    check("docx：表格 doc-table", '<table class="doc-table">' in html)
    check("docx：tblHeader 首行 thead/th", "<thead><tr><th" in html)
    check("docx：首行全加粗也作为表头", html.count("<thead>") == 2, html.count("<thead>"))
    check("docx：gridSpan -> colspan", 'colspan="2"' in html)
    check("docx：vMerge -> rowspan", 'rowspan="2"' in html)
    check("docx：单元格底纹", "background:#d9e2f3" in html)
    check("docx：单元格文本只出现一次", html.count("单元格唯一文本") == 1)
    check("docx：表格外文本只出现一次", html.count("表格后段落") == 1)

    check("docx：PNG 转 data URI", "data:image/png;base64," in html)
    check("docx：图片类名 doc-img", 'class="doc-img"' in html)
    check("docx：EMU 尺寸换算 200x100",
          'width="200"' in html and 'height="100"' in html)
    check("docx：SVG 跳过并输出占比说明",
          "doc-note" in html and "SVG" in html)

    check("docx：分页符 <hr class=\"doc-page-break\">", '<hr class="doc-page-break">' in html)
    check("docx：段内换行 <br>", "换行前<br>换行后" in html)
    check("docx：空段落不输出 <p></p>", "<p></p>" not in html)
    check("docx：空段落保留为间距 doc-gap", 'class="doc-gap"' in html)
    check("docx：XSS 被转义",
          "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html)
    check("docx：文档顺序（标题在表格前、表格在 XSS 前）",
          html.find("第一章 标题") < html.find("跨列表头") < html.find("&lt;script&gt;"))

    check("docx：坏文件返回 None", office_preview.render("docx", b"not a zip") is None)
    check("docx：空数据返回 None", office_preview.render("docx", b"") is None)
    check("docx：未知类型返回 None", office_preview.render("doc", make_docx()) is None)


def test_xlsx() -> None:
    data = make_xlsx()
    html = office_preview.render("xlsx", data)
    check("xlsx：可渲染", bool(html))
    if not html:
        return
    assert_no_active_markup("xlsx", html)

    check("xlsx：sheet-tabs 导航", '<nav class="sheet-tabs">' in html)
    check("xlsx：锚点 1", '<a href="#sheet-1">数据</a>' in html)
    check("xlsx：锚点 2", '<a href="#sheet-2">汇总</a>' in html)
    check("xlsx：section 类", '<section class="sheet" id="sheet-1">' in html and
          '<section class="sheet" id="sheet-2">' in html)
    check("xlsx：列表头 A..", "<th>A</th>" in html and "<th>H</th>" in html)
    check("xlsx：行号列", '<th class="row-no">1</th>' in html and
          '<th class="row-no">2</th>' in html)
    check("xlsx：日期格式", "2023-03-15" in html)
    check("xlsx：日期时间自定义格式", "2023-03-15 18:00" in html)
    check("xlsx：百分比", "12.50%" in html)
    check("xlsx：千分位", "1,234,567.89" in html)
    check("xlsx：保留两位小数", "3.14" in html and "3.14159" not in html)
    check("xlsx：公式显示缓存值", ">84<" in html or ">84</td>" in html)
    check("xlsx：公式写入 title", 'title="=B2*2"' in html)
    check("xlsx：错误值正常显示", "#N/A" in html)
    check("xlsx：布尔值", "TRUE" in html)
    check("xlsx：inlineStr", "内联文本" in html)
    check("xlsx：横向合并 colspan", 'colspan="2"' in html)
    check("xlsx：纵向合并 rowspan", 'rowspan="2"' in html)
    check("xlsx：合并锚点单元格只出现一次", html.count("合并标题") == 1)
    check("xlsx：空行 5 被跳过", '<th class="row-no">5</th>' not in html)
    check("xlsx：空行之后的第 6 行保留", '<th class="row-no">6</th>' in html)
    check("xlsx：第二个工作表内容", "合计" in html and "100.5" in html)
    check("xlsx：坏文件返回 None", office_preview.render("xlsx", b"broken") is None)


def test_pptx() -> None:
    html = office_preview.render("pptx", make_pptx())
    check("pptx：可渲染", bool(html))
    if not html:
        return
    assert_no_active_markup("pptx", html)

    check("pptx：幻灯片小节", '<section class="slide"' in html)
    check("pptx：幻灯片编号标题", "<h3>幻灯片 1</h3>" in html)
    check("pptx：第二页按顺序渲染",
          "<h3>幻灯片 2</h3>" in html and
          html.find("<h3>幻灯片 1</h3>") < html.find("<h3>幻灯片 2</h3>"))
    check("pptx：第二页标题", "<h4>第二页标题</h4>" in html)
    check("pptx：sldSz 比例", 'data-aspect="1.7778"' in html)
    check("pptx：标题占位符 h4", "<h4>季度汇报</h4>" in html)
    check("pptx：项目符号列表", "<ul><li>第一点</li>" in html)
    check("pptx：加粗 run", "<strong>重点内容</strong>" in html)
    check("pptx：字号与颜色", "font-size:32px" in html and "color:#ff0000" in html)
    check("pptx：图片 data URI", "data:image/png;base64," in html)
    check("pptx：图片尺寸 96x72", 'width="96"' in html and 'height="72"' in html)
    check("pptx：表格 doc-table", '<table class="doc-table">' in html)
    check("pptx：表格加粗首行 thead",
          "<thead><tr><th><strong>表头</strong></th>" in html)
    check("pptx：坏文件返回 None", office_preview.render("pptx", b"broken") is None)


def test_odf() -> None:
    odt = make_odf(ODT_CONTENT, {"Pictures/pic.png": PNG_BYTES})
    html = office_preview.render("odt", odt)
    check("odt：可渲染", bool(html))
    if html:
        assert_no_active_markup("odt", html)
        check("odt：标题 h1", "<h1>文档标题</h1>" in html)
        check("odt：自动样式加粗斜体",
              "<em><strong>强调文字</strong></em>" in html or
              ("<strong>" in html and "强调文字" in html and "<em>" in html))
        check("odt：列表", "<ul><li>列表第一项</li>" in html)
        check("odt：表格", '<table class="doc-table">' in html)
        check("odt：表头行", "<thead><tr><td><p>列A</p></td>" in html)
        check("odt：图片 data URI", "data:image/png;base64," in html)
        check("odt：图片宽高 76x57", 'width="76"' in html and 'height="57"' in html)
        check("odt：超链接", '<a href="https://example.com/odf"' in html)
        check("odt：XSS 被转义", "&lt;script&gt;" in html and "<script" not in html.lower())
        check("odt：分页", '<hr class="doc-page-break">' in html)
    check("odt：坏文件返回 None", office_preview.render("odt", b"broken") is None)

    ods = make_odf(ODS_CONTENT)
    html = office_preview.render("ods", ods)
    check("ods：可渲染", bool(html))
    if html:
        check("ods：sheet 导航", '<nav class="sheet-tabs"><a href="#sheet-1">表一</a></nav>' in html)
        check("ods：sheet 小节", '<section class="sheet" id="sheet-1">' in html)
        check("ods：表格数据",
              '<table class="doc-table">' in html and "<td><p>2</p></td>" in html)

    odp = make_odf(ODP_CONTENT)
    html = office_preview.render("odp", odp)
    check("odp：可渲染", bool(html))
    if html:
        check("odp：两页幻灯片", "<h3>幻灯片 1</h3>" in html and "<h3>幻灯片 2</h3>" in html)
        check("odp：本页文本", "第一页正文" in html and "第二页标题" in html)


def test_limits() -> None:
    check("limit：未知 kind 返回 None", office_preview.render("zip", b"PK") is None)
    check("limit：None 数据返回 None", office_preview.render("docx", None) is None)  # type: ignore[arg-type]


def make_perf_docx(paragraphs: int) -> bytes:
    rows = []
    for index in range(paragraphs):
        rows.append(
            '<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>性能段落 %d %s</w:t></w:r>'
            "<w:r><w:t>正常文本内容用于验证解析</w:t></w:r></w:p>"
            % (index, base64.b16encode(os.urandom(8)).decode("ascii"))
        )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="%s"><w:body>%s<w:sectPr/></w:body></w:document>'
        % (W_NS, "".join(rows))
    )
    return make_zip({"word/document.xml": document})


def test_performance() -> None:
    paragraphs = 15000
    data = make_perf_docx(paragraphs)
    while len(data) < 1_100_000 and paragraphs < 240000:
        paragraphs = int(paragraphs * 1.5)
        data = make_perf_docx(paragraphs)
    start = time.perf_counter()
    html = office_preview.render("docx", data)
    elapsed = time.perf_counter() - start
    check("性能：1MB 级 DOCX 可渲染", bool(html),
          "%.2f MB, %d 段" % (len(data) / 1048576.0, paragraphs))
    check("性能：解析耗时 < 15s", elapsed < 15.0, "%.3fs" % elapsed)
    check("性能：输出非空且含段落", bool(html) and "性能段落" in (html or ""))
    print("      1MB 级 DOCX：%.2f MB / %d 段 / 解析 %.3fs / HTML %.2f MB"
          % (len(data) / 1048576.0, paragraphs, elapsed, len(html or "") / 1048576.0))


def test_xml_sanity() -> None:
    """Fixtures themselves must be well-formed XML (catches broken fixtures early)."""
    for name, payload in (
        ("docx document", DOCX_DOCUMENT),
        ("docx styles", DOCX_STYLES),
        ("xlsx sheet1", XLSX_SHEET1),
        ("pptx slide", PPTX_SLIDE),
        ("odt content", ODT_CONTENT),
    ):
        try:
            ET.fromstring(payload)
            check("fixture XML 合法：" + name, True)
        except ET.ParseError as exc:
            check("fixture XML 合法：" + name, False, exc)


def main() -> int:
    print("== office_preview 合成夹具测试 ==")
    test_xml_sanity()
    test_docx()
    test_xlsx()
    test_pptx()
    test_odf()
    test_limits()
    test_performance()
    if FAILS:
        print("\nFAILED (%d): %s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("\nALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
