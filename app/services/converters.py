"""File conversion services (Word ⇄ PDF, DOCX ⇄ DOCX/TXT).

High-fidelity Word → PDF uses LibreOffice when installed. A built-in
ReportLab renderer is used as a portable fallback so the feature still works
on a machine without office software. PDF → Word keeps paragraph structure,
headings and page breaks, with OCR used for image-only PDFs when Tesseract is
available.
"""
from __future__ import annotations

import io
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from ..config import settings
from .docx_io import DocxBuilder, DocxParagraph, DocxTable, read_docx
from .extract import (
    ExtractionError,
    count_words,
    extract_file,
    find_libreoffice,
)
from .smartpage import _font_names, _inline_markup, _pdf_footer, _pdf_styles


@dataclass
class ConversionResult:
    output_path: Path
    fmt: str
    method: str
    notes: list[str] = field(default_factory=list)
    page_count: int = 1


def tesseract_available() -> bool:
    if settings.tesseract_cmd and Path(settings.tesseract_cmd).exists():
        return True
    if shutil.which("tesseract"):
        return True
    return Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe").exists()


def capabilities() -> dict:
    libreoffice = find_libreoffice()
    return {
        "libreoffice": bool(libreoffice),
        "libreoffice_path": libreoffice,
        "high_fidelity_word_pdf": bool(libreoffice),
        "pdf_to_word": True,
        "ocr": tesseract_available(),
        "formats": {
            "pdf": [".docx", ".doc", ".txt", ".md"],
            "docx": [".pdf", ".doc", ".txt", ".md"],
            "txt": [".docx", ".pdf", ".doc", ".md", ".txt"],
        },
    }


def _unique_stem(stem: str) -> str:
    stem = re.sub(r"[^\w\-. ]+", "", stem, flags=re.UNICODE).strip(" ._-")
    return (stem or "document")[:80]


# ------------------------------------------------------- documents to PDF
def _docx_to_pdf_fallback(source: Path, destination: Path) -> ConversionResult:
    """A portable Word → PDF renderer using the document's text structure."""
    try:
        content = read_docx(source)
    except Exception as exc:  # noqa: BLE001
        raise ExtractionError(f"Could not open the Word document: {exc}") from exc

    all_text = "\n".join(paragraph.text for paragraph in content.paragraphs)
    fonts = _font_names("Calibri", all_text)
    accent = "#4f46e5"
    base_style = _pdf_styles(fonts, 10.5, accent)
    title_style = base_style["title"]
    heading_style = base_style["heading"]
    subheading_style = base_style["subheading"]
    body_style = base_style["paragraph"]
    bullet_style = base_style["bullet"]
    meta_style = base_style["meta"]

    margins = content.margins_mm
    left_margin = max(14, int(margins.get("left", 22)))
    right_margin = max(14, int(margins.get("right", 22)))
    top_margin = max(14, int(margins.get("top", 22)))
    bottom_margin = max(16, int(margins.get("bottom", 22)))
    usable_width = A4[0] - (left_margin + right_margin) * mm

    def run_markup(paragraph: DocxParagraph) -> str:
        pieces: list[str] = []
        for run in paragraph.runs:
            text = run.text
            if not text:
                continue
            text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            if run.bold:
                text = f"<b>{text}</b>"
            if run.italic:
                text = f"<i>{text}</i>"
            if run.underline:
                text = f"<u>{text}</u>"
            pieces.append(text)
        return "".join(pieces)

    story = []
    title_done = False
    number = 0
    for item in content.items:
        if isinstance(item, DocxTable):
            rows = []
            for row in item.rows:
                cells = [
                    Paragraph(_inline_markup(" ".join(cell.split()))[:1200], meta_style)
                    for cell in row
                ]
                if cells:
                    rows.append(cells)
            if rows:
                column_count = max(len(row) for row in rows)
                for row in rows:
                    while len(row) < column_count:
                        row.append(Paragraph("", meta_style))
                table = Table(rows, colWidths=[usable_width / column_count] * column_count)
                table.setStyle(
                    TableStyle(
                        [
                            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#d1d5db")),
                            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f4f6")),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"),
                            ("LEFTPADDING", (0, 0), (-1, -1), 5),
                            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                            ("TOPPADDING", (0, 0), (-1, -1), 4),
                            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                        ]
                    )
                )
                story.append(table)
                story.append(Spacer(1, 6))
            continue

        if not item.text.strip():
            continue
        markup = run_markup(item) or _inline_markup(item.text)
        if item.style == "title" and not title_done:
            story.append(Paragraph(markup, title_style))
            story.append(
                HRFlowable(
                    width="100%", thickness=1,
                    color=colors.HexColor(accent), spaceAfter=10,
                )
            )
            title_done = True
        elif item.style == "heading":
            story.append(
                Paragraph(
                    markup,
                    title_style if item.level <= 1 else heading_style if item.level == 2 else subheading_style,
                )
            )
        elif item.style in {"bullet", "number"}:
            if item.style == "number":
                number += 1
                bullet = f"{number}."
            else:
                bullet = "•"
            story.append(Paragraph(markup, bullet_style, bulletText=bullet))
        elif item.style == "subheading":
            story.append(Paragraph(markup, subheading_style))
        elif item.style == "quote":
            story.append(Paragraph(markup, base_style["quote"]))
        else:
            alignment = {
                "center": 1, "right": 2, "both": 4, "justify": 4,
            }.get(item.alignment, 0)
            style = ParagraphStyle("DocxBody", parent=body_style, alignment=alignment)
            story.append(Paragraph(markup, style))

    if not story:
        story = [Paragraph("This document has no readable text.", body_style)]

    doc = SimpleDocTemplate(
        str(destination),
        pagesize=A4,
        leftMargin=left_margin * mm,
        rightMargin=right_margin * mm,
        topMargin=top_margin * mm,
        bottomMargin=(bottom_margin + 5) * mm,
        title=source.stem,
        author="DocMind",
    )
    source_name = source.name
    doc.build(
        story,
        onFirstPage=lambda canvas, template: _pdf_footer(
            canvas, template, accent=accent, source=source_name
        ),
        onLaterPages=lambda canvas, template: _pdf_footer(
            canvas, template, accent=accent, source=source_name
        ),
    )
    pages = len(PdfReader(str(destination)).pages)
    notes = [
        "Rendered with DocMind's built-in layout engine. Install LibreOffice for exact "
        "Word pagination and full image fidelity."
    ]
    if content.image_count:
        notes.append(
            f"The document contains {content.image_count} embedded image(s); "
            "the built-in PDF renderer focuses on text and tables."
        )
    return ConversionResult(destination, "pdf", "builtin", notes, pages)


def _docx_to_pdf(source: Path, destination: Path) -> ConversionResult:
    if find_libreoffice():
        with tempfile.TemporaryDirectory(prefix="docmind-convert-") as tmp:
            try:
                from .extract import convert_with_libreoffice

                converted = convert_with_libreoffice(source, "pdf", Path(tmp))
                destination.write_bytes(converted.read_bytes())
                pages = len(PdfReader(str(destination)).pages)
                return ConversionResult(
                    destination,
                    "pdf",
                    "libreoffice",
                    ["Converted with LibreOffice for high-fidelity layout."],
                    pages,
                )
            except ExtractionError as exc:
                note = f"LibreOffice conversion failed ({exc}); used the built-in renderer."
                fallback = _docx_to_pdf_fallback(source, destination)
                fallback.notes.insert(0, note)
                return fallback
    return _docx_to_pdf_fallback(source, destination)


def _text_to_pdf(source: Path, destination: Path) -> ConversionResult:
    with tempfile.TemporaryDirectory(prefix="docmind-text-") as tmp:
        docx_path = Path(tmp) / "converted.docx"
        _text_to_docx(source, docx_path)
        return _docx_to_pdf(docx_path, destination)


# --------------------------------------------------------- PDF → Word
def _ocr_page(page) -> str:
    try:
        import pytesseract
        from PIL import Image

        if settings.tesseract_cmd:
            pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
        elif Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe").exists():
            pytesseract.pytesseract.tesseract_cmd = (
                r"C:\Program Files\Tesseract-OCR\tesseract.exe"
            )
        pytesseract.get_tesseract_version()
        pix = page.get_pixmap(dpi=220)
        image = Image.open(io.BytesIO(pix.tobytes("png")))
        return pytesseract.image_to_string(image)
    except Exception:  # noqa: BLE001
        return ""


def _pdf_pages_with_layout(source: Path) -> tuple[list[list[dict]], list[str]]:
    """Return per-page blocks with a rough heading signal, plus notes."""
    notes: list[str] = []
    pages: list[list[dict]] = []
    try:
        import fitz  # PyMuPDF

        with fitz.open(str(source)) as pdf:
            for page in pdf:
                blocks: list[dict] = []
                data = page.get_text("dict")
                page_text = page.get_text("text") or ""
                if len(page_text.strip()) < 30:
                    ocr_text = _ocr_page(page)
                    if ocr_text.strip():
                        notes.append("OCR was used for one or more scanned pages.")
                        for paragraph in re.split(r"\n\s*\n", ocr_text):
                            cleaned = " ".join(paragraph.split())
                            if cleaned:
                                blocks.append({"text": cleaned, "heading": False})
                        pages.append(blocks)
                        continue
                for block in data.get("blocks", []):
                    if block.get("type") != 0:
                        continue
                    lines = block.get("lines", [])
                    if not lines:
                        continue
                    text_parts = []
                    sizes: list[float] = []
                    bold_votes = 0
                    for line in lines:
                        for span in line.get("spans", []):
                            text_parts.append(span.get("text", ""))
                            if span.get("size"):
                                sizes.append(float(span["size"]))
                            if "bold" in (span.get("font", "") or "").lower():
                                bold_votes += 1
                    text = " ".join(" ".join(text_parts).split())
                    if not text:
                        continue
                    avg_size = sum(sizes) / len(sizes) if sizes else 10
                    heading = avg_size >= 14 or (
                        len(text) < 90
                        and not text.endswith((".", "!", "?", ","))
                        and (bold_votes > 0 or avg_size >= 12.5)
                    )
                    blocks.append({"text": text, "heading": heading, "size": avg_size})
                pages.append(blocks)
        return pages, notes
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        notes.append(f"Advanced PDF layout was unavailable ({exc}); used basic extraction.")

    try:
        reader = PdfReader(str(source))
        for page in reader.pages:
            text = page.extract_text() or ""
            blocks = []
            for paragraph in re.split(r"\n\s*\n", text):
                cleaned = " ".join(paragraph.split())
                if cleaned:
                    blocks.append({"text": cleaned, "heading": False})
            pages.append(blocks)
    except Exception as exc:  # noqa: BLE001
        raise ExtractionError(f"Could not read the PDF: {exc}") from exc
    return pages, notes


def _pdf_to_docx(source: Path, destination: Path) -> ConversionResult:
    pages, notes = _pdf_pages_with_layout(source)
    if not any(pages):
        raise ExtractionError(
            "This PDF has no extractable text. Install Tesseract OCR to convert scanned PDFs."
        )
    title = Path(source).stem.replace("_", " ").replace("-", " ").strip().title()
    builder = DocxBuilder(
        font_family="Calibri",
        base_size=11,
        margin_mm=20,
        footer_source=source.name,
    )
    typed_pages = 0
    for page_index, blocks in enumerate(pages):
        if not blocks:
            continue
        for block in blocks:
            text = block["text"].strip()
            if not text:
                continue
            if block.get("heading"):
                builder.add_heading(text, level=1 if block.get("size", 10) >= 16 else 2)
            else:
                builder.add_paragraph(text)
        typed_pages += 1
        if page_index < len(pages) - 1:
            builder.add_page_break()
    if not typed_pages:
        raise ExtractionError("No text could be extracted from this PDF.")
    builder.save(destination, title=title)
    notes.append(
        "Paragraphs, headings and page breaks were preserved. Complex tables and "
        "design elements may need manual touch-up in Word."
    )
    return ConversionResult(destination, "docx", "pymupdf", notes, max(1, len(pages)))


# --------------------------------------------------------- Text → DOCX
def _text_to_docx(source: Path, destination: Path) -> ConversionResult:
    try:
        raw = source.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        raw = source.read_text(encoding="cp1252", errors="replace")
    raw = raw.replace("\r\n", "\n").replace("\r", "\n")
    title = source.stem.replace("_", " ").replace("-", " ").strip().title()
    builder = DocxBuilder(
        font_family="Nirmala UI" if re.search(r"[\u0900-\u097F]", raw) else "Calibri",
        base_size=11,
        margin_mm=22,
        footer_source=source.name,
    )
    blocks = [block.strip() for block in re.split(r"\n\s*\n", raw) if block.strip()]
    for block in blocks:
        heading = re.match(r"^(#{1,6})\s+(.*)$", block)
        if heading:
            builder.add_heading(heading.group(2).strip(), level=min(len(heading.group(1)), 3))
        elif re.match(r"^[-*+]\s+", block):
            for line in block.split("\n"):
                line = re.sub(r"^[-*+]\s+", "", line).strip()
                if line:
                    builder.add_bullet(line)
        elif re.match(r"^\d+[.)]\s+", block):
            for line in block.split("\n"):
                line = line.strip()
                if line:
                    builder.add_paragraph(line)
        else:
            builder.add_paragraph(block)
    if not blocks:
        raise ExtractionError("The text file is empty.")
    builder.save(destination, title=title or "Document")
    words = count_words(raw)
    return ConversionResult(
        destination,
        "docx",
        "text",
        ["Plain text converted to a styled Word document."],
        max(1, (words + 499) // 500),
    )


# ------------------------------------------------------------- text/legacy
def _to_txt(source: Path, destination: Path) -> ConversionResult:
    result = extract_file(source)
    text_parts: list[str] = []
    for block in result.blocks:
        if block.type in {"title", "heading", "subheading"}:
            text_parts.append(block.text)
            text_parts.append("=" * min(60, len(block.text)))
        elif block.type == "bullet":
            text_parts.append(f"- {block.text}")
        else:
            text_parts.append(block.text)
    text = "\n\n".join(part for part in text_parts if part).strip() or result.text
    destination.write_text(text, encoding="utf-8")
    return ConversionResult(
        destination,
        "txt",
        "extract",
        ["Formatting was removed; text content was preserved."],
        result.page_count,
    )


def convert_file(source: Path, target: str, output_dir: Path) -> ConversionResult:
    """Convert ``source`` to ``target`` (pdf | docx | txt)."""
    target = target.lower().lstrip(".")
    if target not in {"pdf", "docx", "txt"}:
        raise ExtractionError("Unsupported target format.")
    ext = source.suffix.lower()
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = _unique_stem(source.stem)
    destination = output_dir / f"{stem}-docmind.{target}"

    if target == ext.lstrip("."):
        destination = output_dir / f"{stem}-copy{ext}"
        shutil.copy2(source, destination)
        return ConversionResult(
            destination, target, "copy", ["The file was already in the requested format."], 1
        )

    if target == "txt":
        return _to_txt(source, destination)

    if target == "docx":
        if ext == ".pdf":
            return _pdf_to_docx(source, destination)
        if ext in {".txt", ".md"}:
            return _text_to_docx(source, destination)
        if ext == ".doc":
            from .extract import convert_with_libreoffice

            converted = convert_with_libreoffice(source, "docx", output_dir)
            if converted != destination:
                shutil.copy2(converted, destination)
            return ConversionResult(
                destination,
                "docx",
                "libreoffice",
                ["Legacy .doc converted to modern .docx with LibreOffice."],
                1,
            )
        raise ExtractionError("This source format cannot be converted to Word.")

    if target == "pdf":
        if ext in {".docx", ".doc"}:
            if ext == ".doc":
                from .extract import convert_with_libreoffice

                with tempfile.TemporaryDirectory(prefix="docmind-legacy-") as tmp:
                    docx_path = convert_with_libreoffice(source, "docx", Path(tmp))
                    result = _docx_to_pdf(docx_path, destination)
                    result.notes.insert(0, "Legacy .doc was converted via LibreOffice.")
                    return result
            return _docx_to_pdf(source, destination)
        if ext in {".txt", ".md"}:
            return _text_to_pdf(source, destination)
        raise ExtractionError("This source format cannot be converted to PDF.")

    raise ExtractionError("Unsupported conversion.")
