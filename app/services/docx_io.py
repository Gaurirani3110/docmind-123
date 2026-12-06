"""Dependency-free DOCX reading and writing.

python-docx relies on lxml, which is unavailable on some locked-down Windows
machines. DOCX is just a ZIP of OOXML parts, so DocMind reads and writes the
format directly with the standard library. This also makes the backend easier
to deploy.

Supported:
- reading paragraph styles (Title, Heading 1-6, lists, quotes) and inline bold
- reading tables and page margins
- writing styled A4 documents with headings, bullets, callouts and a footer
"""
from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree as ET

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XML_NS = "http://www.w3.org/XML/1998/namespace"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
CP_NS = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
DC_NS = "http://purl.org/dc/elements/1.1/"
DCTERMS_NS = "http://purl.org/dc/terms/"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

ET.register_namespace("w", W_NS)
ET.register_namespace("r", R_NS)


def _q(tag: str) -> str:
    return f"{{{W_NS}}}{tag}"


def _attr(element, name: str, default: str = "") -> str:
    return element.get(_q(name), default)


@dataclass
class DocxRun:
    text: str
    bold: bool = False
    italic: bool = False
    underline: bool = False


@dataclass
class DocxParagraph:
    text: str
    style: str = "normal"  # normal | title | heading | subheading | bullet | number | quote
    level: int = 0
    runs: list[DocxRun] = field(default_factory=list)
    alignment: str = "left"


@dataclass
class DocxTable:
    rows: list[list[str]]
    style: str = "table"


@dataclass
class DocxContent:
    items: list[DocxParagraph | DocxTable] = field(default_factory=list)
    margins_mm: dict[str, float] = field(
        default_factory=lambda: {"top": 22.0, "bottom": 22.0, "left": 22.0, "right": 22.0}
    )
    image_count: int = 0

    @property
    def paragraphs(self) -> list[DocxParagraph]:
        return [item for item in self.items if isinstance(item, DocxParagraph)]


# ------------------------------------------------------------------ read
def _style_map(zf: zipfile.ZipFile) -> dict[str, str]:
    mapping: dict[str, str] = {}
    try:
        styles_xml = zf.read("word/styles.xml")
    except KeyError:
        return mapping
    try:
        root = ET.fromstring(styles_xml)
    except ET.ParseError:
        return mapping
    for style in root.findall(_q("style")):
        style_id = _attr(style, "styleId")
        name_el = style.find(_q("name"))
        name = _attr(name_el, "val") if name_el is not None else ""
        if style_id:
            mapping[style_id] = name or style_id
    return mapping


def _classify_style(style_id: str, style_name: str, has_numbering: bool) -> tuple[str, int]:
    combined = f"{style_id} {style_name}".lower().replace("_", " ").replace("-", " ")
    heading_match = re.search(r"heading\s*([1-6])", combined)
    if heading_match:
        return "heading", int(heading_match.group(1))
    if "title" in combined:
        return "title", 0
    if "subtitle" in combined:
        return "subheading", 0
    if "quote" in combined:
        return "quote", 0
    if "list" in combined or has_numbering:
        if "number" in combined:
            return "number", 1
        return "bullet", 1
    return "normal", 0


def _run_text(run_element) -> str:
    parts: list[str] = []
    for child in run_element:
        tag = child.tag
        if tag == _q("t"):
            parts.append(child.text or "")
        elif tag == _q("tab"):
            parts.append("\t")
        elif tag in {_q("br"), _q("cr")}:
            parts.append("\n")
        elif tag == _q("noBreakHyphen"):
            parts.append("-")
    return "".join(parts)


def _paragraph_runs(paragraph) -> list[DocxRun]:
    runs: list[DocxRun] = []
    for run_el in paragraph.iter(_q("r")):
        text = _run_text(run_el)
        if not text:
            continue
        r_pr = run_el.find(_q("rPr"))
        bold = italic = underline = False
        if r_pr is not None:
            bold_el = r_pr.find(_q("b"))
            bold = bold_el is not None and _attr(bold_el, "val", "true") not in {"0", "false"}
            italic_el = r_pr.find(_q("i"))
            italic = italic_el is not None and _attr(italic_el, "val", "true") not in {"0", "false"}
            underline_el = r_pr.find(_q("u"))
            underline = underline_el is not None and _attr(underline_el, "val", "none") != "none"
        runs.append(DocxRun(text, bold, italic, underline))
    return runs


def _paragraph_text(paragraph) -> str:
    return "".join(run.text for run in _paragraph_runs(paragraph)).strip()


def _read_paragraph(paragraph, style_map: dict[str, str]) -> DocxParagraph:
    p_pr = paragraph.find(_q("pPr"))
    style_id = ""
    has_numbering = False
    alignment = "left"
    if p_pr is not None:
        style_el = p_pr.find(_q("pStyle"))
        if style_el is not None:
            style_id = _attr(style_el, "val")
        has_numbering = p_pr.find(_q("numPr")) is not None
        jc = p_pr.find(_q("jc"))
        if jc is not None:
            alignment = _attr(jc, "val", "left")
    style_name = style_map.get(style_id, style_id)
    style, level = _classify_style(style_id, style_name, has_numbering)
    runs = _paragraph_runs(paragraph)
    text = "".join(run.text for run in runs).strip()
    return DocxParagraph(text=text, style=style, level=level, runs=runs, alignment=alignment)


def _read_table(table) -> DocxTable:
    rows: list[list[str]] = []
    for row in table.findall(_q("tr")):
        cells: list[str] = []
        for cell in row.findall(_q("tc")):
            cell_parts: list[str] = []
            for paragraph in cell.findall(".//" + _q("p")):
                text = _paragraph_text(paragraph)
                if text:
                    cell_parts.append(text)
            cells.append(" ".join(cell_parts).strip())
        if any(cells):
            rows.append(cells)
    return DocxTable(rows=rows)


def _read_margins(body) -> dict[str, float]:
    sect = body.find(_q("sectPr"))
    if sect is None:
        sect = body.find(".//" + _q("sectPr"))
    margins = {"top": 22.0, "bottom": 22.0, "left": 22.0, "right": 22.0}
    if sect is None:
        return margins
    pg_mar = sect.find(_q("pgMar"))
    if pg_mar is None:
        return margins
    for key in margins:
        raw = _attr(pg_mar, key)
        if raw:
            try:
                margins[key] = round(float(raw) / 56.6929, 1)
            except ValueError:
                pass
    return margins


def read_docx(path: Path) -> DocxContent:
    try:
        with zipfile.ZipFile(path) as zf:
            try:
                document_xml = zf.read("word/document.xml")
            except KeyError as exc:
                raise ValueError("Not a valid DOCX file (missing word/document.xml).") from exc
            style_map = _style_map(zf)
            image_count = 0
            for name in zf.namelist():
                if name.startswith("word/media/"):
                    image_count += 1
    except zipfile.BadZipFile as exc:
        raise ValueError("Not a valid DOCX file.") from exc

    root = ET.fromstring(document_xml)
    body = root.find(_q("body"))
    if body is None:
        raise ValueError("The DOCX document has no body.")
    content = DocxContent(margins_mm=_read_margins(body), image_count=image_count)
    for child in body:
        if child.tag == _q("p"):
            paragraph = _read_paragraph(child, style_map)
            if paragraph.text:
                content.items.append(paragraph)
        elif child.tag == _q("tbl"):
            table = _read_table(child)
            if table.rows:
                content.items.append(table)
    return content


# ----------------------------------------------------------------- write
def _twips(mm_value: float) -> int:
    return int(round(mm_value * 56.6929))


def _half_points(size_pt: float) -> int:
    return max(2, int(round(size_pt * 2)))


def _tint(hex_color: str, strength: float = 0.9) -> str:
    value = hex_color.replace("#", "")[:6]
    try:
        r, g, b = (int(value[i : i + 2], 16) for i in (0, 2, 4))
        r = int(r + (255 - r) * strength)
        g = int(g + (255 - g) * strength)
        b = int(b + (255 - b) * strength)
        return f"{r:02X}{g:02X}{b:02X}"
    except ValueError:
        return "EEF2FF"


class DocxBuilder:
    """Small, explicit OOXML writer used across DocMind."""

    def __init__(
        self,
        *,
        font_family: str = "Calibri",
        base_size: float = 10.5,
        margin_mm: float = 22.0,
        accent: str = "#4f46e5",
        footer_source: str = "",
    ):
        self.font_family = font_family
        self.base_size = base_size
        self.margin_mm = margin_mm
        self.accent = accent.replace("#", "")[:6] or "4F46E5"
        self.footer_source = footer_source
        self.document = ET.Element(_q("document"))
        self.body = ET.SubElement(self.document, _q("body"))
        self.title = "DocMind document"
        self._footer = bool(footer_source)

    # -- internal helpers -------------------------------------------------
    def _run(
        self,
        paragraph,
        text: str,
        *,
        size: float | None = None,
        bold: bool = False,
        italic: bool = False,
        underline: bool = False,
        color: str | None = None,
    ):
        run = ET.SubElement(paragraph, _q("r"))
        r_pr = ET.SubElement(run, _q("rPr"))
        fonts = ET.SubElement(r_pr, _q("rFonts"))
        for key in ("ascii", "hAnsi", "eastAsia", "cs"):
            fonts.set(_q(key), self.font_family)
        if bold:
            ET.SubElement(r_pr, _q("b"))
            ET.SubElement(r_pr, _q("bCs"))
        if italic:
            ET.SubElement(r_pr, _q("i"))
            ET.SubElement(r_pr, _q("iCs"))
        if color:
            color_el = ET.SubElement(r_pr, _q("color"))
            color_el.set(_q("val"), color.replace("#", "").upper())
        size_el = ET.SubElement(r_pr, _q("sz"))
        size_el.set(_q("val"), str(_half_points(size or self.base_size)))
        size_cs = ET.SubElement(r_pr, _q("szCs"))
        size_cs.set(_q("val"), str(_half_points(size or self.base_size)))
        if underline:
            underline_el = ET.SubElement(r_pr, _q("u"))
            underline_el.set(_q("val"), "single")
        text_el = ET.SubElement(run, _q("t"))
        text_el.set(f"{{{XML_NS}}}space", "preserve")
        text_el.text = text
        return run

    def _paragraph(
        self,
        *,
        text: str = "",
        size: float | None = None,
        bold: bool = False,
        italic: bool = False,
        color: str | None = None,
        align: str | None = None,
        before: float = 0,
        after: float = 3,
        keep_next: bool = False,
        shading: str | None = None,
        bottom_border: str | None = None,
        left_indent_mm: float = 0,
        hanging_mm: float = 0,
        bullet: str | None = None,
    ):
        paragraph = ET.SubElement(self.body, _q("p"))
        p_pr = ET.SubElement(paragraph, _q("pPr"))
        if keep_next:
            ET.SubElement(p_pr, _q("keepNext"))
        if bottom_border:
            p_bdr = ET.SubElement(p_pr, _q("pBdr"))
            bottom = ET.SubElement(p_bdr, _q("bottom"))
            bottom.set(_q("val"), "single")
            bottom.set(_q("sz"), "6")
            bottom.set(_q("space"), "2")
            bottom.set(_q("color"), bottom_border.replace("#", "").upper())
        if shading:
            shd = ET.SubElement(p_pr, _q("shd"))
            shd.set(_q("val"), "clear")
            shd.set(_q("color"), "auto")
            shd.set(_q("fill"), shading)
        spacing = ET.SubElement(p_pr, _q("spacing"))
        spacing.set(_q("before"), str(int(before * 20)))
        spacing.set(_q("after"), str(int(after * 20)))
        spacing.set(_q("line"), str(int(1.08 * 240)))
        spacing.set(_q("lineRule"), "auto")
        if left_indent_mm or hanging_mm:
            ind = ET.SubElement(p_pr, _q("ind"))
            if left_indent_mm:
                ind.set(_q("left"), str(_twips(left_indent_mm)))
            if hanging_mm:
                ind.set(_q("hanging"), str(_twips(hanging_mm)))
        if align:
            jc = ET.SubElement(p_pr, _q("jc"))
            jc.set(_q("val"), align)
        if bullet:
            self._run(paragraph, bullet, size=size, color=self.accent)
            self._run(paragraph, " ", size=size)
        if text:
            self._run(
                paragraph,
                text,
                size=size,
                bold=bold,
                italic=italic,
                color=color,
            )
        return paragraph

    # -- public API -------------------------------------------------------
    def add_title(self, text: str) -> None:
        self._paragraph(
            text=text,
            size=self.base_size * 1.85,
            bold=True,
            color="111827",
            after=self.base_size * 0.35,
            bottom_border=self.accent,
        )

    def add_subtitle(self, text: str) -> None:
        self._paragraph(text=text, size=self.base_size * 1.06, color="6B7280", after=1)

    def add_meta(self, text: str) -> None:
        self._paragraph(
            text=text, size=max(6.5, self.base_size * 0.76), italic=True, color="6B7280", after=3
        )

    def add_heading(self, text: str, level: int = 1) -> None:
        if level <= 1:
            self._paragraph(
                text=text, size=self.base_size * 1.24, bold=True, color=self.accent,
                before=self.base_size * 0.8, after=self.base_size * 0.28, keep_next=True,
            )
        else:
            self._paragraph(
                text=text, size=self.base_size * 1.08, bold=True, color="111827",
                before=self.base_size * 0.5, after=2, keep_next=True,
            )

    def add_paragraph(self, text: str) -> None:
        for part in str(text).split("\n"):
            if part.strip():
                self._paragraph(text=part.strip(), size=self.base_size, after=self.base_size * 0.4)

    def add_bullet(self, text: str, marker: str = "•") -> None:
        for part in str(text).split("\n"):
            if part.strip():
                self._paragraph(
                    text=part.strip(), size=self.base_size, bullet=marker,
                    left_indent_mm=6, hanging_mm=3.5, after=self.base_size * 0.25,
                )

    def add_key(self, text: str) -> None:
        self._paragraph(
            text=text, size=self.base_size, shading=_tint(self.accent, 0.9),
            after=self.base_size * 0.35, left_indent_mm=1.5,
        )

    def add_quote(self, text: str) -> None:
        self._paragraph(
            text=text, size=self.base_size, italic=True, color="4B5563",
            left_indent_mm=5, after=self.base_size * 0.35,
        )

    def add_divider(self) -> None:
        self._paragraph(after=3, bottom_border="E5E7EB")

    def add_page_break(self) -> None:
        paragraph = ET.SubElement(self.body, _q("p"))
        run = ET.SubElement(paragraph, _q("r"))
        br = ET.SubElement(run, _q("br"))
        br.set(_q("type"), "page")

    def add_table(self, rows: list[list[str]]) -> None:
        if not rows:
            return
        columns = max(len(row) for row in rows)
        table = ET.SubElement(self.body, _q("tbl"))
        tbl_pr = ET.SubElement(table, _q("tblPr"))
        width = ET.SubElement(tbl_pr, _q("tblW"))
        width.set(_q("w"), "0")
        width.set(_q("type"), "auto")
        borders = ET.SubElement(tbl_pr, _q("tblBorders"))
        for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
            border = ET.SubElement(borders, _q(edge))
            border.set(_q("val"), "single")
            border.set(_q("sz"), "4")
            border.set(_q("space"), "0")
            border.set(_q("color"), "D1D5DB")
        for row in rows:
            tr = ET.SubElement(table, _q("tr"))
            for index in range(columns):
                cell = ET.SubElement(tr, _q("tc"))
                tc_pr = ET.SubElement(cell, _q("tcPr"))
                tc_w = ET.SubElement(tc_pr, _q("tcW"))
                tc_w.set(_q("w"), str(int(9000 / columns)))
                tc_w.set(_q("type"), "dxa")
                paragraph = ET.SubElement(cell, _q("p"))
                text = row[index] if index < len(row) else ""
                self._run(paragraph, text, size=self.base_size - 0.5)
        self._paragraph(after=2)

    def save(self, path: Path, *, title: str | None = None) -> None:
        title = title or self.title
        self.title = title
        sect = ET.SubElement(self.body, _q("sectPr"))
        footer_ref = None
        if self._footer:
            footer_ref = ET.SubElement(sect, _q("footerReference"))
            footer_ref.set(_q("type"), "default")
            footer_ref.set(f"{{{R_NS}}}id", "rIdFooter1")
        pg_sz = ET.SubElement(sect, _q("pgSz"))
        pg_sz.set(_q("w"), "11906")
        pg_sz.set(_q("h"), "16838")
        pg_mar = ET.SubElement(sect, _q("pgMar"))
        bottom = self.margin_mm + 6 if self._footer else self.margin_mm
        pg_mar.set(_q("top"), str(_twips(self.margin_mm)))
        pg_mar.set(_q("right"), str(_twips(self.margin_mm)))
        pg_mar.set(_q("bottom"), str(_twips(bottom)))
        pg_mar.set(_q("left"), str(_twips(self.margin_mm)))
        pg_mar.set(_q("header"), "708")
        pg_mar.set(_q("footer"), "708")
        pg_mar.set(_q("gutter"), "0")

        document_xml = ET.tostring(self.document, encoding="utf-8", xml_declaration=True)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        content_types = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="{CONTENT_NS}">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  {'<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>' if self._footer else ''}
</Types>"""

        package_rels = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="{PKG_REL_NS}">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
</Relationships>"""

        document_rels = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="{PKG_REL_NS}">
  {'<Relationship Id="rIdFooter1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>' if self._footer else ''}
</Relationships>"""

        core = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="{CP_NS}" xmlns:dc="{DC_NS}" xmlns:dcterms="{DCTERMS_NS}" xmlns:xsi="{XSI_NS}">
  <dc:title>{_xml_escape(title)}</dc:title>
  <dc:creator>DocMind</dc:creator>
  <cp:lastModifiedBy>DocMind</cp:lastModifiedBy>
  <dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created>
  <dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified>
</cp:coreProperties>"""

        footer_xml = ""
        if self._footer:
            footer_xml = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:ftr xmlns:w="{W_NS}" xmlns:r="{R_NS}">
  <w:p>
    <w:pPr><w:jc w:val="left"/></w:pPr>
    <w:r><w:rPr>{self._footer_rpr()}</w:rPr><w:t xml:space="preserve">{_xml_escape(self.footer_source[:110])} · Page </w:t></w:r>
    <w:fldSimple w:instr=" PAGE ">
      <w:r><w:rPr>{self._footer_rpr()}</w:rPr><w:t>1</w:t></w:r>
    </w:fldSimple>
  </w:p>
</w:ftr>"""

        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", package_rels)
            zf.writestr("word/document.xml", document_xml)
            zf.writestr("word/_rels/document.xml.rels", document_rels)
            zf.writestr("docProps/core.xml", core)
            if footer_xml:
                zf.writestr("word/footer1.xml", footer_xml)

    def _footer_rpr(self) -> str:
        size = str(_half_points(max(6.5, self.base_size * 0.7)))
        return (
            f'<w:rFonts w:ascii="{self.font_family}" w:hAnsi="{self.font_family}" '
            f'w:eastAsia="{self.font_family}" w:cs="{self.font_family}"/>'
            f'<w:color w:val="9CA3AF"/><w:sz w:val="{size}"/><w:szCs w:val="{size}"/>'
        )


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
